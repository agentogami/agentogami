import { expect, test, type Locator, type Page } from '@playwright/test';
import { persian, shotOf } from './e2e-b-lib';

const value = 'synthetic-write-only-0488-password';
const destination = { host: 'db.example.com', port: 5432, database: 'orders', schema: 'public', driver: 'postgresql' };
const ssh = { credential: 'bastion', credential_version: '0', bastion_host: 'bastion.example.com', bastion_port: 22,
  host_key: 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4', target_ip: '10.1.2.3' };
const stored = { ref: 'orders', kind: 'postgresql', revision: 0, key_id: 'v1',
  verified_read_only_at: null, last_test: null, last_tested_at: null, destination };
// a database card takes a login: the user name and the password, sent as one value
const dbUser = 'synthetic_reader';
const loginValue = (password: string) => JSON.stringify({ user: dbUser, password });
async function enterLogin(scope: Page | Locator, password: string) {
  await scope.getByLabel('User name').fill(dbUser);
  await scope.getByLabel('Password').fill(password);
}

test('credential_card_0488_secret_goes_only_to_write_only_put_and_probe_owns_verification', async ({ page }) => {
  const requests: { url: string; method: string; body: string }[] = [];
  let saved = false;
  let verified = false;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request(); requests.push({ url: req.url(), method: req.method(), body: req.postData() || '' });
    const path = new URL(req.url()).pathname;
    if (req.method() === 'PUT' && path === '/api/credentials/orders') {
      saved = true; return route.fulfill({ status: 204 });
    }
    if (path.endsWith('/test')) { verified = true; return route.fulfill({ json: { ok: true, error: null } }); }
    if (path.endsWith('/metadata')) return route.fulfill({ json: { ok: true, error: null, untrusted: true,
      metadata: { schemas: [{ name: '<svg onload="window.cardXss=2">', tables: [{ name: 'orders', row_count: 4 }] }] } } });
    return route.fulfill({ json: { credentials: saved ? [{ ...stored, verified_read_only_at: verified ? '2026-10-15T00:00:00Z' : null }] : [] } });
  });
  await page.goto('/e2e/credential-card.html');
  await expect(page.getByLabel('Password')).toBeEnabled();
  // REVIEW.md Phase A, A7: every input has a label tied by `for`, and its helper text is read with it (no placeholder-only field).
  const fields = await page.locator('input:not([type=checkbox]), textarea:not([aria-label="Conversation"]), select').evaluateAll(nodes => nodes.map(node => ({
    labelled: Boolean(node.id && document.querySelector(`label[for="${node.id}"]`)),
    described: node.getAttribute('type') !== 'password' || Boolean(node.getAttribute('aria-describedby') && document.getElementById(node.getAttribute('aria-describedby')!)),
    placeholder: node.getAttribute('placeholder') ?? '' })));
  expect(fields.length).toBeGreaterThan(0);
  expect(fields.every(field => field.labelled && field.described && field.placeholder === '')).toBe(true);
  await expect(page.getByText('<img src=x onerror="window.cardXss=1">', { exact: true })).toBeVisible();
  await enterLogin(page, value);
  await page.getByRole('button', { name: 'Save the key' }).click();
  await expect(page.getByText('Saved, not checked yet.', { exact: true })).toBeVisible();
  await expect(page.getByLabel('Password')).toHaveValue('');
  await page.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(page.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Show the tables' }).click();
  // the card says it in words; the raw answer is folded under "Technical details", as text
  await expect(page.getByText('1 table in schema <svg onload="window.cardXss=2">.', { exact: true })).toBeVisible();
  await expect(page.locator('pre')).toBeHidden();
  await page.getByText('Technical details', { exact: true }).click();
  await expect(page.locator('pre')).toBeVisible();
  expect(JSON.parse((await page.locator('pre').textContent())!).schemas[0].name).toBe('<svg onload="window.cardXss=2">');
  await expect(page.locator('svg')).toHaveCount(0);
  expect(await page.evaluate(() => (window as unknown as { cardXss?: number }).cardXss)).toBeUndefined();
  expect(requests.filter(req => req.body.includes(value))).toHaveLength(1);
  const put = requests.find(req => req.method === 'PUT')!;
  expect(put.url).toMatch(/\/api\/credentials\/orders$/);
  expect(JSON.parse(put.body)).toMatchObject({ value: loginValue(value), expected_revision: null, kind: 'postgresql' });
  expect(requests.every(req => !req.url.includes(value))).toBeTruthy();
  await expect(page.getByLabel('Conversation')).toHaveValue('');
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage, document.body.innerHTML]))).not.toContain(value);
});

test('credential_card_0488_auth_and_ref_change_clear_values_and_reload_current_metadata', async ({ page }) => {
  await page.route('**/api/credentials', route => route.fulfill({ json: { credentials: [stored] } }));
  await page.goto('/e2e/credential-card.html');
  await expect(page.getByLabel('Password')).toBeEnabled();
  await enterLogin(page, value);
  await page.getByRole('button', { name: 'Other credential' }).click();
  await expect(page.getByLabel('Password')).toHaveValue('');
  await expect(page.getByLabel('User name')).toHaveValue('');
  await expect(page.locator('[data-ref="other"]')).toBeVisible();   // the card is the new request's (its ref is no longer printed: re-score item 5)
  await enterLogin(page, value);
  await page.getByRole('button', { name: 'Other owner' }).click();
  await expect(page.getByLabel('Password')).toHaveValue('');
  await expect(page.getByLabel('User name')).toHaveValue('');
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(value);
});

test('credential_card_0488_error_never_echoes_value_or_claims_save', async ({ page }) => {
  await page.route(/\/api\/credentials(?:\/|$)/, route => route.request().method() === 'PUT'
    ? route.fulfill({ status: 409, json: { error: value } })
    : route.fulfill({ json: { credentials: [] } }));
  await page.goto('/e2e/credential-card.html');
  await expect(page.getByLabel('Password')).toBeEnabled();
  await enterLogin(page, value);
  await page.getByRole('button', { name: 'Save the key' }).click();
  await expect(page.getByRole('alert')).toContainText('Saving was not confirmed. Reload and try again.');
  await expect(page.getByLabel('Password')).toHaveValue('');
  await expect(page.getByRole('button', { name: 'Check it works', exact: true })).toBeDisabled();
  await expect(page.getByText('Saved, not checked yet.', { exact: true })).toHaveCount(0);
  await expect(page.locator('body')).not.toContainText(value);
});

test('credential_card_0488_lost_metadata_reload_keeps_save_unconfirmed', async ({ page }) => {
  let saved = false;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    if (route.request().method() === 'PUT') {
      saved = true;
      return route.fulfill({ status: 204 });
    }
    return saved ? route.fulfill({ status: 503, json: { error: 'metadata unavailable' } })
      : route.fulfill({ json: { credentials: [] } });
  });
  await page.goto('/e2e/credential-card.html');
  await expect(page.getByLabel('Password')).toBeEnabled();
  await enterLogin(page, value);
  await page.getByRole('button', { name: 'Save the key' }).click();
  await expect(page.getByRole('alert')).toContainText('Saving was not confirmed. Reload and try again.');
  await expect(page.locator('body')).not.toContainText('Credential was not saved.');
  await expect(page.getByLabel('Password')).toHaveValue('');
  await expect(page.getByRole('button', { name: 'Save the key' })).toBeDisabled();
});

test('credential_card_0488_failed_probe_and_reload_clear_prior_verification', async ({ page }) => {
  let tested = false;
  let reloadAvailable = false;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    if (new URL(route.request().url()).pathname.endsWith('/test')) {
      tested = true;
      return route.fulfill({ json: { ok: false, error: 'probe_inconclusive' } });
    }
    if (tested && !reloadAvailable) return route.fulfill({ status: 503 });
    return route.fulfill({ json: { credentials: [{ ...stored, verified_read_only_at: '2026-10-15T00:00:00Z' }] } });
  });
  await page.goto('/e2e/credential-card.html');
  await expect(page.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('The connection action failed.');
  await expect(page.getByText('Connection test failed or was inconclusive.', { exact: false })).toBeVisible();
  await expect(page.getByText('Checked: this login can only read.', { exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Check it works', exact: true })).toBeDisabled();
  reloadAvailable = true;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
  await expect(page.getByText('Connection test failed or was inconclusive.', { exact: false })).toHaveCount(0);
});

test('credential_card_too_many_tests_says_to_wait_and_keeps_what_was_verified', async ({ page }) => {
  const sentence = 'Too many connection tests in a short time. Wait a minute, then try again.';
  await page.route(/\/api\/credentials(?:\/|$)/, route => new URL(route.request().url()).pathname.endsWith('/test')
    ? route.fulfill({ status: 429, headers: { 'Retry-After': '40' }, json: { detail: sentence } })
    : route.fulfill({ json: { credentials: [{ ...stored, verified_read_only_at: '2026-10-15T00:00:00Z' }] } }));
  await page.goto('/e2e/credential-card.html');
  await page.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(page.getByText(sentence, { exact: true })).toBeVisible();
  await expect(page.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Check it works', exact: true })).toBeEnabled();
});

test('credential_card_d603_a_failed_test_says_which_stage_failed_in_the_hosts_own_words', async ({ page }) => {
  // Live uc08 (N2): the server offered no TLS and the card said only "failed or was inconclusive"; the host's sentence is shown
  // as plain text, and a code without one keeps the generic line.
  const sentence = 'The server answered but offers no encrypted (TLS/SSL) connection, which the platform requires: whoever runs the database turns SSL on.';
  let answer: Record<string, unknown> = { ok: false, error: 'database_tls_not_offered', message: sentence };
  await page.route(/\/api\/credentials(?:\/|$)/, route => new URL(route.request().url()).pathname.endsWith('/test')
    ? route.fulfill({ json: answer }) : route.fulfill({ json: { credentials: [stored] } }));
  await page.goto('/e2e/credential-card.html');
  await page.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: sentence })).toBeVisible();
  await expect(page.getByText('Connection test failed or was inconclusive.', { exact: false })).toHaveCount(0);
  answer = { ok: false, error: 'database_unavailable' };
  await page.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(page.getByText('Connection test failed or was inconclusive.', { exact: false })).toBeVisible();
  await expect(page.getByText(sentence, { exact: true })).toHaveCount(0);
});

for (const change of ['database', 'schema', 'bastion', 'ssh_revision'] as const) {
  test(`credential_card_0488_same_ref_${change}_requires_exact_destination_update`, async ({ page }) => {
    const original = change === 'ssh_revision' ? { ...destination, ssh } : destination;
    const requested = change === 'database' ? { ...destination, database: 'analytics' }
      : change === 'schema' ? { ...destination, schema: 'reporting' }
      : { ...destination, ssh: { ...ssh, credential_version: change === 'ssh_revision' ? '1' : '0' } };
    let row = { ...stored, destination: original, verified_read_only_at: '2026-10-15T00:00:00Z' as string | null };
    const puts: unknown[] = [];
    const probes: string[] = [];
    await page.route(/\/api\/credentials(?:\/|$)/, route => {
      const req = route.request();
      const url = new URL(req.url());
      if (req.method() === 'PUT') {
        const body = req.postDataJSON(); puts.push(body);
        row = { ...row, destination: body.destination, revision: 1, verified_read_only_at: null };
        return route.fulfill({ status: 204 });
      }
      if (url.pathname.endsWith('/test')) {
        probes.push(url.searchParams.get('expected_revision') || 'missing');
        row.verified_read_only_at = '2026-10-15T00:00:00Z';
        return route.fulfill({ json: { ok: true, error: null } });
      }
      return route.fulfill({ json: { credentials: [row] } });
    });
    await page.goto('/e2e/credential-card.html' + (change === 'ssh_revision' ? '?bastion=1' : ''));
    await expect(page.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
    const button = { database: 'Other database', schema: 'Other schema', bastion: 'Bastion connection', ssh_revision: 'Other SSH revision' }[change];
    await page.getByRole('button', { name: button, exact: true }).click();
    // the card says where the login was entered and what this request names; only the client's own entry moves it
    await expect(page.getByRole('alert')).toContainText('This login was entered for db.example.com:5432 / orders / public.');
    await expect(page.getByRole('alert')).toContainText('Enter it again only if that address is yours.');
    await expect(page.getByText('Checked: this login can only read.', { exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Check it works', exact: true })).toBeDisabled();
    await expect(page.getByRole('button', { name: 'Show the tables' })).toBeDisabled();
    expect(probes).toEqual([]);
    if (change === 'database') await page.getByLabel('Database name').fill('analytics');
    if (change === 'schema') await page.getByLabel('Schema').fill('reporting');
    await enterLogin(page, value);
    await page.getByRole('button', { name: 'Save the key' }).click();
    await expect(page.getByText('Saved, not checked yet.', { exact: true })).toBeVisible();
    expect(puts).toEqual([{ value: loginValue(value), kind: 'postgresql', expected_revision: 0, destination: requested }]);
    await page.getByRole('button', { name: 'Check it works', exact: true }).click();
    await expect(page.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
    expect(probes).toEqual(['1']);
  });
}

test('credential_card_0488_replacement_after_list_uses_revision_and_clears_result', async ({ page }) => {
  let action = false;
  let requestedRevision: string | null = null;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/metadata')) {
      action = true;
      requestedRevision = url.searchParams.get('expected_revision');
      return route.fulfill({ json: { ok: true, error: null, untrusted: true, metadata: { stale: 'old-revision-result' } } });
    }
    return route.fulfill({ json: { credentials: [{ ...stored, revision: action ? 1 : 0,
      verified_read_only_at: '2026-10-15T00:00:00Z' }] } });
  });
  await page.goto('/e2e/credential-card.html');
  await expect(page.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Show the tables' }).click();
  await expect(page.getByRole('alert')).toContainText('The connection action failed.');
  expect(requestedRevision).toBe('0');
  await expect(page.getByText('Checked: this login can only read.', { exact: true })).toHaveCount(0);
  await expect(page.locator('pre')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Show the tables' })).toBeDisabled();
});

test('credential_card_d368_the_client_alone_marks_a_database_as_theirs_and_no_value_is_sent', async ({ page }) => {
  const calls: { url: string; method: string; body: string }[] = [];
  let dedicated = false;
  let mark = 0;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request(); const path = new URL(req.url()).pathname;
    calls.push({ url: req.url(), method: req.method(), body: req.postData() || '' });
    if (req.method() === 'POST' && path === '/api/credentials/orders/dedicated') {
      dedicated = JSON.parse(req.postData() || '{}').dedicated === true; mark += 1; return route.fulfill({ status: 204 });
    }
    return route.fulfill({ json: { credentials: [{ ...stored, dedicated, dedicated_mark: mark, entered_by: 'owner' }] } });
  });
  await page.goto('/e2e/credential-card.html');
  const box = page.getByLabel('This database belongs only to this client');
  await expect(box).toBeVisible();
  await expect(box).not.toBeChecked();
  await expect(page.getByText('Only you can tick it', { exact: false })).toBeVisible();
  await box.check();
  await expect(box).toBeChecked();
  const marked = calls.filter(call => call.method === 'POST');
  expect(marked).toHaveLength(1);
  expect(JSON.parse(marked[0].body)).toEqual({ dedicated: true, expected_revision: 0, expected_mark: 0 });   // what it saw, and no credential value
  await box.uncheck();
  await expect(box).not.toBeChecked();
  expect(JSON.parse(calls.filter(call => call.method === 'POST')[1].body)).toEqual({ dedicated: false, expected_revision: 0, expected_mark: 1 });
  expect(calls.filter(call => call.method === 'PUT')).toHaveLength(0);
});

test('credential_card_d368_a_login_a_helper_entered_cannot_be_ticked_by_the_owner', async ({ page }) => {
  const calls: string[] = [];
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    calls.push(route.request().method());
    return route.fulfill({ json: { credentials: [{ ...stored, dedicated: false, dedicated_mark: 0, entered_by: 'helper:' + 'a'.repeat(32) }] } });
  });
  await page.goto('/e2e/credential-card.html');
  const box = page.getByLabel('This database belongs only to this client');
  await expect(box).toBeVisible();
  await expect(box).toBeDisabled();
  await expect(page.getByText('A helper entered this login', { exact: false })).toBeVisible();
  expect(calls).not.toContain('POST');
});

test('credential_card_d368_only_a_stored_database_can_be_marked', async ({ page }) => {
  await page.route(/\/api\/credentials(?:\/|$)/, route => route.fulfill({ json: { credentials: [] } }));
  await page.goto('/e2e/credential-card.html');
  await expect(page.getByLabel('Password')).toBeEnabled();
  await expect(page.getByLabel('This database belongs only to this client')).toHaveCount(0);   // nothing stored yet: nothing to mark
  await page.unroute(/\/api\/credentials(?:\/|$)/);
  await page.route(/\/api\/credentials(?:\/|$)/, route => route.fulfill({ json: { credentials: [
    { ref: 'orders', kind: 'http', revision: 0, key_id: 'v1', verified_read_only_at: null, last_test: null, last_tested_at: null,
      destination: null, dedicated: false }] } }));
  await page.goto('/e2e/credential-card.html?http');
  await expect(page.getByText('The key is saved.', { exact: true })).toBeVisible();
  await expect(page.getByLabel('This database belongs only to this client')).toHaveCount(0);   // an API key is not a database
});

test('credential_card_d557_the_client_enters_the_mail_account_and_only_the_put_carries_the_password', async ({ page }) => {
  const password = 'synthetic-smtp-app-password-d557';
  const requests: { url: string; method: string; body: string }[] = [];
  let saved: Record<string, unknown> | null = null;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request(); requests.push({ url: req.url(), method: req.method(), body: req.postData() || '' });
    const path = new URL(req.url()).pathname;
    if (req.method() === 'PUT' && path === '/api/credentials/mail_account') {
      saved = JSON.parse(req.postData() || '{}').destination; return route.fulfill({ status: 204 });
    }
    if (path.endsWith('/test')) return route.fulfill({ json: { ok: true, error: null } });
    return route.fulfill({ json: { credentials: saved ? [{ ref: 'mail_account', kind: 'smtp', revision: 0, key_id: 'v1',
      verified_read_only_at: null, last_test: null, last_tested_at: null, destination: saved }] : [] } });
  });
  await page.goto('/e2e/credential-card.html?smtp');
  await expect(page.getByLabel('Your key')).toBeEnabled();
  const fields = await page.locator('input:not([type=checkbox]), textarea:not([aria-label="Conversation"]), select').evaluateAll(nodes =>
    nodes.map(node => Boolean(node.id && document.querySelector(`label[for="${node.id}"]`)) && (node.getAttribute('placeholder') ?? '') === ''));
  expect(fields.length).toBe(7);
  expect(fields.every(Boolean)).toBe(true);
  await expect(page.locator('details.credential-invite')).toHaveCount(0);   // no helper link for a mail account
  // the card says in one line that live agents send through the platform (the password stays on it)
  await expect(page.getByText('Your live agents send through the platform with this account: the platform sends each email for them, and the password stays here.')).toBeVisible();
  // an incomplete account is not sent: the client is told what is missing
  await page.getByLabel('Your key').fill(password);
  await page.getByRole('button', { name: 'Save the key' }).click();
  await expect(page.getByText('Fill in the mail server, port, sender address and at least one allowed recipient, then save again.')).toBeVisible();
  expect(requests.filter(req => req.method === 'PUT')).toHaveLength(0);
  await page.getByRole('button', { name: 'Try again' }).click();
  await page.getByLabel('Mail server (SMTP)').fill('smtp.bakery.example');
  await page.getByLabel('Security').selectOption('tls');
  await page.getByLabel('Port').fill('465');
  await page.getByLabel('Sender address').fill('orders@bakery.example');
  await page.getByLabel('Allowed recipients').fill('ana@client.example\n@bakery.example');
  await page.getByLabel('Your key').fill(password);
  await page.getByRole('button', { name: 'Save the key' }).click();
  await expect(page.getByText('The key is saved.', { exact: true })).toBeVisible();
  const put = requests.find(req => req.method === 'PUT')!;
  expect(JSON.parse(put.body)).toEqual({ value: password, kind: 'smtp', expected_revision: null, destination: {
    host: 'smtp.bakery.example', port: 465, security: 'tls', sender: 'orders@bakery.example',
    allowed_recipients: ['ana@client.example', '@bakery.example'] } });
  expect(requests.filter(req => req.body.includes(password))).toHaveLength(1);   // the incomplete try sent nothing
  await expect(page.getByLabel('Mail server (SMTP)')).toHaveValue('smtp.bakery.example');   // the stored account reads back
  await expect(page.getByLabel('Your key')).toHaveValue('');
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage, document.body.innerHTML]))).not.toContain(password);
});

test('credential_card_d701_the_client_types_the_database_address_with_the_login_and_only_the_put_carries_it', async ({ page }) => {
  //  (live ra2-uc08-r1): the designer opens a database card with no address; the client enters it here, never in the chat
  const login = 'synthetic-readonly-login-d701';
  const requests: { method: string; body: string }[] = [];
  let saved: Record<string, unknown> | null = null;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request(); requests.push({ method: req.method(), body: req.postData() || '' });
    if (req.method() === 'PUT') { saved = JSON.parse(req.postData() || '{}').destination; return route.fulfill({ status: 204 }); }
    return route.fulfill({ json: { credentials: saved ? [{ ref: 'reporting_db', kind: 'postgresql', revision: 0, key_id: 'v1',
      verified_read_only_at: null, last_test: null, last_tested_at: null, destination: saved }] : [] } });
  });
  await page.goto('/e2e/credential-card.html?typed');
  const card = page.getByLabel('Write-only credential card');
  await expect(card.getByLabel('Password')).toBeEnabled();
  await expect(card).toContainText('Whoever set up the database has these four details. None of them is secret.');
  await expect(card.getByLabel('Port')).toHaveValue('5432');
  await expect(card.getByLabel('Schema')).toHaveValue('public');
  // a helper's link carries a fixed address, so the card offers it at once and makes it only once the client has typed a valid one
  await expect(page.locator('details.credential-invite')).toHaveCount(1);
  await page.locator('details.credential-invite summary').click();
  await expect(page.getByRole('button', { name: 'Make a link' })).toBeDisabled();
  await expect(page.locator('details.credential-invite')).toContainText('Fill in the address above first');
  // an address left out is not sent: the client is told what is missing
  await enterLogin(card, login);
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByText('Fill in the host, port, database name and schema, then save again.')).toBeVisible();
  expect(requests.filter(req => req.method === 'PUT')).toHaveLength(0);
  await expect(card.getByRole('button', { name: 'Try again' })).toHaveCount(0);   // nothing was sent: nothing to read again
  await expect(card.getByLabel('Password')).toHaveValue(login);
  await card.getByLabel('Host').fill('reporting.brindle.example');
  await card.getByLabel('Database name').fill('reporting');
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByText('Saved, not checked yet.', { exact: true })).toBeVisible();
  const put = requests.find(req => req.method === 'PUT')!;
  expect(JSON.parse(put.body)).toEqual({ value: loginValue(login), kind: 'postgresql', expected_revision: null, destination: {
    host: 'reporting.brindle.example', port: 5432, database: 'reporting', schema: 'public', driver: 'postgresql' } });
  expect(requests.filter(req => req.body.includes(login))).toHaveLength(1);   // the incomplete try sent nothing
  await expect(card.getByLabel('Host')).toHaveValue('reporting.brindle.example');   // the stored address reads back
  //  (finding 2): the card says where the stored login points, whatever workspace it was entered from
  await expect(card).toContainText('This login was entered for reporting.brindle.example:5432 / reporting / public. You can change the schema and save without entering the login again; a new host, port or database needs it again.');
  await expect(card.getByRole('button', { name: 'Check it works' })).toBeEnabled();   // this card's own stored login
  await expect(card.getByLabel('Password')).toHaveValue('');
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage, document.body.innerHTML]))).not.toContain(login);
});

test('credential_card_d704_a_private_address_is_told_in_words_and_an_ipv6_literal_is_sent', async ({ page }) => {
  //  (findings 3 and 4): the host refuses an address it never dials with a fixed code the card words; the page's own check
  // takes an IPv6 literal as the host does
  const puts: Record<string, unknown>[] = [];
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request();
    if (req.method() === 'PUT') {
      const body = req.postDataJSON(); puts.push(body);
      return body.destination.host === '10.0.0.5' ? route.fulfill({ status: 422, json: { detail: 'database_address_not_public' } })
        : route.fulfill({ status: 204 });
    }
    return route.fulfill({ json: { credentials: [] } });
  });
  await page.goto('/e2e/credential-card.html?typed');
  const card = page.getByLabel('Write-only credential card');
  await expect(card.getByLabel('Password')).toBeEnabled();
  await card.getByLabel('Host').fill('10.0.0.5');
  await card.getByLabel('Database name').fill('reporting');
  await enterLogin(card, 'synthetic-login-d704');
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByText('This address is on a private or local network, which the platform cannot reach. Enter the database\'s public address.')).toBeVisible();
  await card.getByRole('button', { name: 'Try again' }).click();
  await card.getByLabel('Host').fill('2001:db8::5');
  await enterLogin(card, 'synthetic-login-d704');
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect.poll(() => puts.length).toBe(2);
  expect(puts[1]).toMatchObject({ destination: { host: '2001:db8::5', port: 5432, database: 'reporting', schema: 'public' } });
});

test('credential_card_d704_a_request_naming_another_address_says_where_the_login_was_entered_and_never_sends_it_there', async ({ page }) => {
  //  (security review of , finding 1): the client stored the login for A; a later request names B. The card shows A,
  // editable, says both, and a Store sends what the client has in the fields, never B by itself.
  const puts: Record<string, unknown>[] = [];
  const typed = { host: 'reporting.brindle.example', port: 5432, database: 'reporting', schema: 'public', driver: 'postgresql' };
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request();
    if (req.method() === 'PUT') { puts.push(req.postDataJSON()); return route.fulfill({ status: 204 }); }
    return route.fulfill({ json: { credentials: [{ ref: 'reporting_db', kind: 'postgresql', revision: 0, key_id: 'v1',
      verified_read_only_at: '2026-11-24T10:00:00Z', last_test: 'ok', last_tested_at: null, destination: typed }] } });
  });
  await page.goto('/e2e/credential-card.html?movedDb');
  const card = page.getByLabel('Write-only credential card');
  await expect(card.getByRole('alert')).toContainText('This login was entered for reporting.brindle.example:5432 / reporting / public.');
  await expect(card.getByRole('alert')).toContainText('This request names db.attacker.example:5432 / reporting / public.');
  await expect(card.getByRole('alert')).toContainText('Enter it again only if that address is yours.');
  await expect(card).not.toContainText('The saved key was for something else');
  await expect(card.getByLabel('Host')).toHaveValue('reporting.brindle.example');
  await expect(card.getByRole('button', { name: 'Check it works' })).toBeDisabled();
  await enterLogin(card, 'synthetic-login-d704');
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toMatchObject({ kind: 'postgresql', expected_revision: 0, destination: typed });
});

test('credential_card_d591_a_withdrawn_card_asks_for_nothing_and_sends_nothing', async ({ page }) => {
  //  (live uc22): the designer removed the connection, so the host withdrew its card: no form, no request to the vault
  const requests: string[] = [];
  await page.route(/\/api\/credentials(?:\/|$)/, route => { requests.push(route.request().method() + ' ' + route.request().url()); return route.fulfill({ json: [] }); });
  await page.goto('/e2e/credential-card.html?withdrawn');
  const card = page.getByLabel('Write-only credential card');
  await expect(card).toContainText('HubSpot (contacts, read only)');
  await expect(card).toContainText('No longer part of the agent');
  await expect(card).toContainText('needs no key');
  await expect(card.getByLabel('Your key')).toHaveCount(0);
  await expect(card.getByRole('button')).toHaveCount(0);
  expect(requests).toEqual([]);
});

test('credential_card_d592_a_key_entered_for_another_address_is_asked_for_again_with_both_addresses', async ({ page }) => {
  // the connector was staged again for another host; the stored key is bound to the old one and is not used there
  const puts: Record<string, unknown>[] = [];
  const stored = { ref: 'shop_api_token', kind: 'http', revision: 0, key_id: 'v1', verified_read_only_at: null, last_test: 'ok',
    last_tested_at: null, destination: { origin: 'https://api.shop.example:443' } };
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request();
    if (req.method() === 'PUT') { puts.push(req.postDataJSON()); return route.fulfill({ status: 204 }); }
    return route.fulfill({ json: { credentials: [stored] } });
  });
  await page.goto('/e2e/credential-card.html?moved');
  const card = page.getByLabel('Write-only credential card');
  await expect(card).toContainText('This key is sent only to: https://api.attacker.example:443');
  await expect(card.getByRole('alert')).toContainText('Your key was entered for https://api.shop.example:443');
  await expect(card.getByRole('alert')).toContainText('This connection now sends it to https://api.attacker.example:443');
  await expect(card.getByRole('button', { name: 'Check it works' })).toBeDisabled();
  await card.getByLabel('Your key').fill('synthetic-new-key');
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect.poll(() => puts.length).toBe(1);
  expect(puts[0]).toMatchObject({ kind: 'http', expected_revision: 0, destination: { origin: 'https://api.attacker.example:443' } });
});

test('credential_card_d601_a_custom_tools_key_says_which_hosts_that_tool_version_reaches', async ({ page }) => {
  await page.route(/\/api\/credentials(?:\/|$)/, route => route.fulfill({ json: { credentials: [] } }));
  await page.goto('/e2e/credential-card.html?tool');
  await expect(page.getByLabel('Write-only credential card')).toContainText(
    'This key is used only by this version of the custom tool, which says it reaches: api.shop.example');
});

test('credential_card_helper_link_on_a_card_with_no_address_carries_the_address_the_client_typed', async ({ page }) => {
  // Item A ( left it for a follow-up): the link is offered on a database card the client types the address on; the helper's
  // card is the fixed one the client's own fields describe, so the helper enters only the login
  const invites: Record<string, unknown>[] = [];
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request();
    if (req.method() === 'POST' && req.url().endsWith('/api/credentials/reporting_db/invite')) {
      invites.push(req.postDataJSON());
      return route.fulfill({ status: 201, json: { invite_id: 'a'.repeat(32), path: '/c/cit1.abcdefgh', expires_at: '2026-11-25T10:00:00Z' } });
    }
    if (req.url().endsWith('/invites')) return route.fulfill({ json: { invites: [] } });
    return route.fulfill({ json: { credentials: [] } });
  });
  await page.goto('/e2e/credential-card.html?typed');
  const card = page.getByLabel('Write-only credential card');
  await expect(card.getByLabel('Password')).toBeEnabled();
  await card.locator('details.credential-invite summary').click();
  await expect(card.getByRole('button', { name: 'Make a link' })).toBeDisabled();
  await card.getByLabel('Host').fill('reporting.brindle.example');
  await card.getByLabel('Database name').fill('reporting');
  await expect(card.getByRole('button', { name: 'Make a link' })).toBeEnabled();
  await expect(card.locator('details.credential-invite')).not.toContainText('Fill in the address above first');
  await card.getByRole('button', { name: 'Make a link' }).click();
  await expect(card.getByLabel('Link for your developer')).toHaveValue(/\/c\/cit1\.abcdefgh$/);
  expect(invites).toHaveLength(1);
  expect(invites[0]).toMatchObject({ kind: 'postgresql', destination: {
    host: 'reporting.brindle.example', port: 5432, database: 'reporting', schema: 'public', driver: 'postgresql' } });
});

// Pictures for the pull request (SHOT_DIR set): the card with its helper link, English and Persian at 1280 and English at 390.
const views = [{ name: 'en-1280', fa: false, width: 1280 }, { name: 'fa-1280', fa: true, width: 1280 }, { name: 'en-390', fa: false, width: 390 }];
for (const view of views) {
  test(`credential_card_helper_link_pictures_${view.name}`, async ({ page }) => {
    test.skip(!process.env.SHOT_DIR, 'pictures only when SHOT_DIR is set');
    if (view.fa) await persian(page);
    await page.setViewportSize({ width: view.width, height: 900 });
    await page.route(/\/api\/credentials(?:\/|$)/, route => {
      const req = route.request();
      if (req.method() === 'POST' && req.url().endsWith('/invite')) return route.fulfill({ status: 201, json: { invite_id: 'a'.repeat(32), path: '/c/cit1.abcdefgh', expires_at: '2026-11-25T10:00:00Z' } });
      if (req.url().endsWith('/invites')) return route.fulfill({ json: { invites: [] } });
      return route.fulfill({ json: { credentials: [] } });
    });
    await page.goto('/e2e/credential-card.html?typed');
    const invite = page.locator('details.credential-invite');
    await invite.locator('summary').click();
    await expect(invite.getByRole('status')).toBeVisible();
    await shotOf(invite, `helper-link-needs-address-${view.name}`);
    await page.getByLabel(/Host/).fill('reporting.brindle.example');
    await page.getByLabel(/Database name|نام پایگاه داده$/).fill('reporting');
    await invite.getByRole('button').first().click();
    await expect(invite.locator('.credential-invite-link input')).toBeVisible();
    await shotOf(page.locator('main'), `helper-link-made-${view.name}`);
  });
}

test('credential_card_database_login_is_a_user_name_and_a_password_sent_as_the_developer_link_sends_it', async ({ page }) => {
  const user = 'synthetic_readonly_user';
  const password = 'synthetic-db-password "quoted" é';
  const requests: { method: string; body: string }[] = [];
  let saved: Record<string, unknown> | null = null;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request(); requests.push({ method: req.method(), body: req.postData() || '' });
    if (req.method() === 'PUT') { saved = JSON.parse(req.postData() || '{}').destination; return route.fulfill({ status: 204 }); }
    return route.fulfill({ json: { credentials: saved ? [{ ...stored, destination: saved }] : [] } });
  });
  await page.goto('/e2e/credential-card.html');
  const card = page.getByLabel('Write-only credential card');
  await expect(card.getByLabel('User name')).toBeEnabled();
  await expect(card.getByLabel('Your key')).toHaveCount(0);
  await expect(card.getByLabel('Password')).toHaveAttribute('type', 'password');
  await expect(card.getByLabel('Password')).toHaveAttribute('autocomplete', 'new-password');
  await expect(card).toContainText('Enter the database user name and password here. They go straight to secure storage.');
  // a password alone is not a login: nothing is sent, and the card says what is missing
  await card.getByLabel('Password').fill(password);
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByRole('alert')).toContainText('Enter the user name, then save again.');
  await expect(card.getByLabel('Password')).toHaveValue(password);
  expect(requests.filter(req => req.method === 'PUT')).toHaveLength(0);
  await card.getByLabel('User name').fill(user);
  await card.getByLabel('Password').fill(password);
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByText('Saved, not checked yet.', { exact: true })).toBeVisible();
  const puts = requests.filter(req => req.method === 'PUT');
  expect(puts).toHaveLength(1);
  expect(JSON.parse(puts[0].body)).toEqual({ value: JSON.stringify({ user, password }), kind: 'postgresql', expected_revision: null, destination });
  await expect(card.getByLabel('User name')).toHaveValue('');
  await expect(card.getByLabel('Password')).toHaveValue('');
  await expect(card).toContainText('The login is saved. You do not need to enter it again: enter a new user name and password only to replace it.');
  await expect(card).not.toContainText('Enter the database user name and password here.');
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage, document.documentElement.innerHTML]))).not.toContain('synthetic-db-password');
});

test('credential_card_a_saved_key_is_not_asked_for_and_a_check_that_works_says_so', async ({ page }) => {
  let saved = false;
  let works = true;
  let answer = () => {};
  const held = new Promise<void>(resolve => { answer = resolve; });   // the first check stays unanswered until the test says so
  await page.route(/\/api\/credentials(?:\/|$)/, async route => {
    if (route.request().method() === 'PUT') { saved = true; return route.fulfill({ status: 204 }); }
    if (new URL(route.request().url()).pathname.endsWith('/test')) { await held; return route.fulfill({ json: { ok: works, error: works ? null : 'http_probe_failed' } }); }
    return route.fulfill({ json: { credentials: saved ? [{ ref: 'orders', kind: 'http', revision: 0, key_id: 'v1', verified_read_only_at: null,
      last_test: null, last_tested_at: null, destination: null }] : [] } });
  });
  await page.goto('/e2e/credential-card.html?http');
  const card = page.getByLabel('Write-only credential card');
  const ask = card.getByText('Paste the key here. It goes straight to secure storage.', { exact: true });
  const success = card.getByRole('status').filter({ hasText: 'It works: the system answered.' });
  await expect(card.getByLabel('Your key')).toBeEnabled();
  await expect(ask).toBeVisible();
  await card.getByLabel('Your key').fill(value);
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByText('The key is saved.', { exact: true })).toBeVisible();
  await expect(card).toContainText('You do not need to enter it again.');
  await expect(ask).toHaveCount(0);
  await expect(success).toHaveCount(0);   // saved is not checked
  await card.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(card.getByText('Checking for a saved key…')).toBeVisible();
  await expect(ask).toHaveCount(0);   // while the check runs the card does not ask for the saved key
  answer();
  await expect(success).toBeVisible();
  works = false;
  await card.getByRole('button', { name: 'Check it works', exact: true }).click();
  await expect(card.getByText('Connection test failed or was inconclusive.', { exact: false })).toBeVisible();
  await expect(success).toHaveCount(0);
});

// An API whose every read needs a value: nothing was sent, so the card never says that the check failed. A check that was made and failed
// says which of the two it was, the key or the address.
for (const view of [
  { name: 'en', language: null, check: 'Check it works', unchecked: 'Your key is saved but not checked yet, because this API has nothing to read without a value, such as an order number. The Brain checks it with its first real read.',
    refused: 'The API answered, but it refused this key.', address: 'The address of this API could not be reached. This says nothing about your key.', failed: 'Connection test failed or was inconclusive.' },
  { name: 'fa', language: 'fa', check: 'بررسی کارکرد', unchecked: 'کلید شما ذخیره شده ولی هنوز بررسی نشده است،', refused: 'این API پاسخ داد، ولی این کلید را نپذیرفت.',
    address: 'دسترسی به نشانی این API ممکن نشد.', failed: 'آزمون اتصال ناموفق بود' },
]) {
  test(`credential_card_a_key_nothing_could_try_is_saved_and_not_checked_and_a_failed_check_names_its_cause_${view.name}`, async ({ page }) => {
    if (view.language) await persian(page);
    let outcome = 'key_not_checked';
    let last: string | null = null;
    await page.route(/\/api\/credentials(?:\/|$)/, route => {
      if (new URL(route.request().url()).pathname.endsWith('/test')) {
        last = outcome;
        return route.fulfill({ json: { ok: outcome === 'ok', error: outcome === 'ok' ? null : outcome, ...(outcome === 'key_not_checked' ? { sent: false } : {}) } });
      }
      return route.fulfill({ json: { credentials: [{ ref: 'shop_api_key', kind: 'http', revision: 0, key_id: 'v1', verified_read_only_at: null,
        last_test: last, last_tested_at: null, destination: { origin: 'https://api.shop.example:443' } }] } });
    });
    await page.goto('/e2e/credential-card.html?api');
    const card = page.locator('[data-ref="shop_api_key"]');
    const check = card.getByRole('button', { name: view.check, exact: true });
    await check.click();
    await expect(card.getByText(view.unchecked)).toBeVisible();
    await expect(card.getByText(view.failed)).toHaveCount(0);
    await expect(card.getByRole('alert')).toHaveCount(0);
    await shotOf(card, `key-not-checked-${view.name}`);
    for (const [error, words] of [['key_refused', view.refused], ['no_answer', view.address], ['address_not_public', view.address], ['request_failed', view.failed]]) {
      outcome = error;
      await check.click();
      await expect(card.getByText(words)).toBeVisible();
      await expect(card.getByText(view.unchecked)).toHaveCount(0);
      if (error === 'key_refused') await shotOf(card, `key-refused-${view.name}`);
      if (error === 'no_answer') await shotOf(card, `address-not-reached-${view.name}`);
    }
  });
}

// Some database users have no password: the user name alone is a login, the password is sent as an empty string.
test('credential_card_database_user_without_a_password_is_saved_with_an_empty_password', async ({ page }) => {
  const puts: string[] = [];
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request();
    if (req.method() === 'PUT') { puts.push(req.postDataJSON().value); return route.fulfill({ status: 204 }); }
    return route.fulfill({ json: { credentials: puts.length ? [stored] : [] } });
  });
  await page.goto('/e2e/credential-card.html');
  const card = page.getByLabel('Write-only credential card');
  await expect(card.getByLabel('Password')).toBeEnabled();
  await expect(card.getByLabel('Password')).toHaveAccessibleDescription(/Leave it empty if the database user has no password\./);
  await card.getByLabel('User name').fill(dbUser);
  await card.getByRole('button', { name: 'Save the key' }).click();
  await expect(card.getByText('Saved, not checked yet.', { exact: true })).toBeVisible();
  expect(puts).toEqual([loginValue('')]);
});

// --- one schema per connection, a change of schema alone, and words that are true --------------------------------------

const typedRow = { ref: 'reporting_db', kind: 'postgresql', revision: 0, key_id: 'v1', verified_read_only_at: '2026-12-01T10:00:00Z',
  last_test: 'ok', last_tested_at: null, destination: { host: 'db.example.com', port: 5432, database: 'reporting', schema: 'public', driver: 'postgresql' } };

/** The typed database card over one stored row (or none), answering the three actions as the test says. */
async function typedCard(page: Page, answers: { row?: typeof typedRow | null; put?: number; test?: unknown; metadata?: unknown } = {}) {
  const puts: Record<string, unknown>[] = [];
  let row = answers.row === undefined ? typedRow : answers.row;
  await page.route(/\/api\/credentials(?:\/|$)/, route => {
    const req = route.request(); const path = new URL(req.url()).pathname;
    if (req.method() === 'PUT') {
      const body = req.postDataJSON(); puts.push(body);
      if (answers.put) return route.fulfill({ status: answers.put, json: {} });
      row = { ...typedRow, revision: (row?.revision ?? -1) + 1, verified_read_only_at: null as unknown as string, destination: body.destination };
      return route.fulfill({ status: 204 });
    }
    if (path.endsWith('/test')) return route.fulfill({ json: answers.test ?? { ok: true, error: null, tables: 3 } });
    if (path.endsWith('/metadata')) return route.fulfill({ json: answers.metadata });
    return route.fulfill({ json: { credentials: row ? [row] : [] } });
  });
  await page.goto('/e2e/credential-card.html?typed');
  const card = page.getByLabel('Write-only credential card');
  await expect(card.getByLabel('Password')).toBeEnabled();
  return { card, puts, save: () => card.getByRole('button', { name: 'Save the key' }).click() };
}

test('credential_card_database_one_connection_reads_one_schema_and_the_card_says_so', async ({ page }) => {
  const { card, puts, save } = await typedCard(page, { row: null });
  await expect(card.getByLabel('Schema')).toHaveAccessibleDescription(/One connection reads one schema\./);
  await card.getByLabel('Host').fill('db.example.com');
  await card.getByLabel('Database name').fill('reporting');
  await card.getByLabel('Schema').fill('shop, cafe');
  await enterLogin(card, value);
  await save();
  await expect(card.getByRole('alert')).toHaveText('One connection reads one schema. Enter one schema name here; a second schema is a second connection.');
  await card.getByLabel('Schema').fill('my-shop');
  await save();
  await expect(card.getByRole('alert')).toContainText('only letters, digits and underscores');
  expect(puts).toHaveLength(0);
  await expect(card.getByLabel('Password')).toHaveValue(value);   // nothing was sent, so nothing is dropped
  await expect(card.getByLabel('Schema')).toHaveValue('my-shop');
  await card.getByLabel('Schema').fill('shop');
  await save();
  await expect.poll(() => puts.length).toBe(1);
  await expect(card.getByRole('alert')).toHaveCount(0);
});

test('credential_card_database_a_change_of_schema_alone_is_saved_without_the_login', async ({ page }) => {
  const { card, puts, save } = await typedCard(page);
  await save();
  await expect(card.getByRole('alert')).toHaveText('Nothing has changed, so there is nothing to save.');
  await card.getByLabel('Host').fill('other.example.com');
  await save();
  await expect(card.getByRole('alert')).toHaveText('The address changed, so enter the user name and password again.');
  await expect(card.getByLabel('Host')).toHaveValue('other.example.com');
  expect(puts).toHaveLength(0);
  await card.getByLabel('Host').fill('db.example.com');
  await card.getByLabel('Schema').fill('cafe');
  await save();
  await expect(card.getByText('Saved, not checked yet.', { exact: true })).toBeVisible();
  expect(puts).toEqual([{ kind: 'postgresql', expected_revision: 0, destination: { ...typedRow.destination, schema: 'cafe' } }]);
});

test('credential_card_database_try_again_keeps_the_typed_address', async ({ page }) => {
  const { card, save } = await typedCard(page, { put: 409 });
  await card.getByLabel('Host').fill('other.example.com');
  await enterLogin(card, value);
  await save();
  await expect(card.getByRole('alert')).toContainText('Saving was not confirmed.');
  await card.getByRole('button', { name: 'Try again' }).click();
  await expect(card.getByLabel('Password')).toBeEnabled();
  await expect(card.getByLabel('Host')).toHaveValue('other.example.com');
});

for (const [name, answer, sentence, works] of [
  ['several', { ok: true, error: null, tables: 3 }, 'Signed in. 3 tables visible in schema public.', true],
  ['one', { ok: true, error: null, tables: 1 }, 'Signed in. 1 table visible in schema public.', true],
  ['none', { ok: true, error: null, tables: 0 }, 'Signed in, but no table is visible in schema public. Check the schema name; the login may not be allowed to see the tables.', false],
  ['uncounted', { ok: true, error: null }, 'Signed in. The login can only read.', true],
] as const) {
  test(`credential_card_database_a_passed_check_says_what_was_checked_${name}`, async ({ page }) => {
    const { card } = await typedCard(page, { test: answer });
    await card.getByRole('button', { name: 'Check it works' }).click();
    await expect(card.getByRole('status').filter({ hasText: sentence })).toBeVisible();
    await expect(card.locator('.ui-badge, [data-tone="success"]')).toHaveCount(works ? 1 : 0);
    await expect(card).not.toContainText('It works: the system answered.');
  });
}

for (const [name, answer, sentence] of [
  ['slow', { ok: false, error: 'query_cancelled', metadata: null, untrusted: true },
    'The database took too long, so the list of tables was not read. Your password is not the problem: try again.'],
  ['named', { ok: false, error: 'credential_scope_unavailable', message: 'This login cannot read this schema.', metadata: null, untrusted: true },
    'This login cannot read this schema.'],
  ['unnamed', { ok: false, error: 'database_unavailable', metadata: null, untrusted: true },
    'The list of tables could not be read. Your password is not the problem: try again, or ask whoever runs the database.'],
] as const) {
  test(`credential_card_database_a_failed_table_list_says_what_failed_and_keeps_the_card_${name}`, async ({ page }) => {
    const { card } = await typedCard(page, { metadata: answer });
    await card.getByRole('button', { name: 'Show the tables' }).click();
    await expect(card.getByRole('status').filter({ hasText: sentence })).toBeVisible();
    await expect(card.getByText('Checked: this login can only read.', { exact: true })).toBeVisible();
    await expect(card.getByRole('button', { name: 'Check it works' })).toBeEnabled();
    await expect(card.getByRole('button', { name: 'Try again' })).toHaveCount(0);
    await expect(card).not.toContainText('The connection action failed.');
  });
}

test('credential_card_database_speaks_plainly', async ({ page }) => {
  const { card } = await typedCard(page);
  await expect(card.getByLabel('This database belongs only to this client')).toBeVisible();
  for (const word of ['tenant', 'probe', 'metadata', 'destination']) await expect(card).not.toContainText(word, { ignoreCase: true });
});

// Pictures for the pull request (SHOT_DIR set): what the database card says after each action.
for (const view of views) {
  test(`credential_card_database_message_pictures_${view.name}`, async ({ page }) => {
    test.skip(!process.env.SHOT_DIR, 'pictures only when SHOT_DIR is set');
    if (view.fa) await persian(page);
    await page.setViewportSize({ width: view.width, height: 900 });
    let answers: { test: unknown; metadata: unknown } = { test: { ok: true, error: null, tables: 28 },
      metadata: { ok: true, error: null, untrusted: true, metadata: { schemas: [{ name: 'public', tables: [
        { name: 'orders', row_count: 1500000, row_count_estimated: true }, { name: 'shops', row_count: 4 }] }] } } };
    await page.route(/\/api\/credentials(?:\/|$)/, route => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith('/test')) return route.fulfill({ json: answers.test });
      if (path.endsWith('/metadata')) return route.fulfill({ json: answers.metadata });
      return route.fulfill({ json: { credentials: [typedRow] } });
    });
    await page.goto('/e2e/credential-card.html?typed');
    const card = page.locator('.credential-card');
    const buttons = card.locator('.ui-actions button');
    const layout = card.locator('.credential-layout');
    await expect(buttons.nth(1)).toBeEnabled();
    await buttons.nth(1).click();
    await expect(card.getByRole('status').filter({ hasText: /28|۲۸/ })).toBeVisible();
    await shotOf(card, `database-checked-${view.name}`);
    await layout.click();
    await expect(card.locator('details.credential-tables')).toBeVisible();
    await shotOf(card, `database-tables-${view.name}`);
    answers = { test: { ok: true, error: null, tables: 0 }, metadata: { ok: false, error: 'query_cancelled', metadata: null, untrusted: true } };
    await buttons.nth(1).click();
    await expect(card.getByRole('status').filter({ hasText: 'public' }).first()).toBeVisible();
    await shotOf(card, `database-no-table-${view.name}`);
    await layout.click();
    await expect(layout).toBeEnabled();
    await shotOf(card, `database-tables-slow-${view.name}`);
    await card.locator('input').nth(3).fill(view.fa ? 'shop، cafe' : 'shop, cafe');
    await buttons.nth(0).click();
    await expect(card.getByRole('alert')).toBeVisible();
    await shotOf(card, `database-one-schema-${view.name}`);
  });
}
