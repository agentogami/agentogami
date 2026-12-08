import { expect, test, type Page } from '@playwright/test';

// Docker feature step 7: "Run it yourself". The client asks the server to build their agent's Docker
// image, waits, and takes the file. The host is answered at the network edge; nothing here builds anything.
const HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';
const ARCHIVE = 'agentogami-bakery-a1b2c3d4e5f6.tar.gz';
const view = (over: Record<string, unknown> = {}) => ({
  configured: true, builder_running: true, status: 'none', reason: null, step: null, version: HASH, current: true,
  name: null, bytes: null, sha256: null, built_at: null, can_build: true, ...over });
const ready = (over: Record<string, unknown> = {}) => view({
  status: 'ready', name: ARCHIVE, bytes: 157_021_120, sha256: 'd5f6f69697977aec' + 'a'.repeat(48),
  built_at: '2026-10-26T15:34:44+00:00', can_build: false, ...over });

async function host(page: Page, first: Record<string, unknown>) {
  let current = first;
  const seen: string[] = [];
  await page.route('**/api/workspaces/ws1/designer/download**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace('/api/workspaces/ws1/designer/download', '');
    seen.push(`${request.method()} ${path || '/'}`);
    if (path === '/file') {
      return route.fulfill({ status: 200, contentType: 'application/gzip', body: 'a tiny stand-in archive',
                             headers: { 'content-disposition': `attachment; filename="${ARCHIVE}"` } });
    }
    if (request.method() === 'POST') current = view({ status: 'building', step: 'building the image', can_build: false });
    return route.fulfill({ json: current });
  });
  return { seen, set: (value: Record<string, unknown>) => { current = value; } };
}

test('the client asks for the download, waits, and takes the file', async ({ page }) => {
  const server = await host(page, view());
  await page.goto('/e2e/designer-cards.html?card=download');
  const panel = page.getByRole('region', { name: 'Run it yourself' });
  await expect(panel).toContainText('Take this agent away as one Docker image');
  await expect(panel.getByRole('button', { name: 'Download', exact: true })).toHaveCount(0);   // nothing to take yet

  await panel.getByRole('button', { name: 'Build the download' }).click();
  await expect(panel.getByRole('status')).toContainText('Building');
  await expect(panel).toContainText('takes a few minutes');
  await expect(panel.getByRole('button', { name: 'Build the download' })).toHaveCount(0);  // never asked for twice
  expect(server.seen.filter(call => call.startsWith('POST'))).toEqual(['POST /build']);

  server.set(ready());
  await expect(panel.getByRole('status')).toContainText('Ready', { timeout: 15_000 });     // the page asks again by itself
  await expect(panel).toContainText(ARCHIVE);
  await expect(panel).toContainText('157 MB');
  await expect(panel.getByRole('status')).toContainText('built');   // when it was built, not which version it is
  await expect(panel).toContainText('d5f6f69697977aec');                                    // its checksum, shortened
  await expect(panel.getByRole('button', { name: 'Build the download' })).toHaveCount(0);

  const download = page.waitForEvent('download');
  await panel.getByRole('button', { name: 'Download', exact: true }).click();
  expect((await download).suggestedFilename()).toBe(ARCHIVE);
  expect(server.seen).toContain('GET /file');
});

test('a build that failed says why and can be asked for again', async ({ page }) => {
  const server = await host(page, view({ status: 'failed', can_build: true,
    reason: 'the image was built but did not pass the smoke: run ended failed' }));
  await page.goto('/e2e/designer-cards.html?card=download');
  const panel = page.getByRole('region', { name: 'Run it yourself' });
  await expect(panel.getByRole('status')).toContainText('Did not build');
  await expect(panel.getByRole('alert')).toContainText('did not pass the smoke');
  await panel.getByRole('button', { name: 'Try again' }).click();
  await expect(panel.getByRole('status')).toContainText('Building');
  expect(server.seen.filter(call => call.startsWith('POST'))).toEqual(['POST /build']);
});

test('a server that cannot build says so, and one that does not offer downloads says so in plain words', async ({ page }) => {
  const server = await host(page, view({ builder_running: false, can_build: false }));
  await page.goto('/e2e/designer-cards.html?card=download');
  const panel = page.getByRole('region', { name: 'Run it yourself' });
  await expect(panel.getByRole('status')).toContainText('Not available');
  await expect(panel).toContainText('Ask whoever runs it');
  await expect(panel.getByRole('button')).toHaveCount(0);

  server.set(view({ configured: false, builder_running: false, status: 'off', can_build: false }));
  await page.reload();
  await expect(panel).toContainText('not offered on this server yet');                  // plain words, no longer nothing at all
  await expect(panel.getByRole('button')).toHaveCount(0);
});

test('while the server builds, the page never says the server cannot build', async ({ page }) => {
  // The builder's heartbeat can be late on a loaded machine; a page that said both at once would be nonsense.
  await host(page, view({ status: 'building', builder_running: false, step: 'building the image', can_build: false }));
  await page.goto('/e2e/designer-cards.html?card=download');
  const panel = page.getByRole('region', { name: 'Run it yourself' });
  await expect(panel.getByRole('status')).toContainText('Building');
  await expect(panel.getByText('not set up to build downloads')).toHaveCount(0);
  await expect(panel.getByRole('status')).toContainText('stopped while it was building');
  await expect(panel.getByRole('button')).toHaveCount(0);     // the request is still waiting: nothing to press
});

test('a page that cannot read the state says so instead of showing nothing', async ({ page }) => {
  await page.route('**/api/workspaces/ws1/designer/download**', route => route.fulfill({ status: 500, json: { detail: 'no' } }));
  await page.goto('/e2e/designer-cards.html?card=download');
  const panel = page.getByRole('region', { name: 'Run it yourself' });
  await expect(panel.getByRole('alert')).toContainText('could not read');
  await expect(panel.getByRole('button', { name: 'Try again' })).toBeVisible();
});

test('a download that the server refuses says so without losing what is on the page', async ({ page }) => {
  await host(page, ready());
  await page.route('**/api/workspaces/ws1/designer/download/file', route =>
    route.fulfill({ status: 409, json: { detail: 'The file is no longer on this server. Build it again.' } }));
  await page.goto('/e2e/designer-cards.html?card=download');
  const panel = page.getByRole('region', { name: 'Run it yourself' });
  await panel.getByRole('button', { name: 'Download', exact: true }).click();
  await expect(panel.getByRole('alert')).toContainText('no longer on this server');
  await expect(panel).toContainText(ARCHIVE);
});
