import { expect, test } from '@playwright/test';
import { readFileSync } from 'node:fs';

test('T05.36 a pasted 5000-character text becomes an attachment, and an attached PDF is answered from its text', async ({ page }, info) => {
  const workspace = process.env.ATTACHMENTS_NATIVE_WORKSPACE!;
  await page.addInitScript(token => localStorage.setItem('agentogami_token', token), process.env.ATTACHMENTS_NATIVE_TOKEN!);
  await page.route('**/v1/**', route => route.fulfill({ json: { pending: [], agents: [], workspaces: [], choices: [], messages: [] } }));
  const starts: Record<string, unknown>[] = [];
  page.on('request', request => { if (request.method() === 'POST' && request.url().endsWith('/runs')) starts.push(request.postDataJSON()); });
  await page.goto(`/workspaces/${workspace}/studio`);
  const box = page.getByRole('textbox', { name: 'Message your designer' });
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled();
  await box.evaluate((element, text) => {
    const clipboardData = new DataTransfer(); clipboardData.setData('text/plain', text);
    element.dispatchEvent(new ClipboardEvent('paste', { clipboardData, bubbles: true, cancelable: true }));
  }, 'Pasted document context. '.repeat(200)); // Exactly 5000 characters.
  await expect(page.getByRole('button', { name: 'Remove Pasted content.txt' })).toBeVisible();
  await expect(box).toHaveValue('');
  expect(starts).toEqual([]);
  await page.getByLabel('Choose attachment files').setInputFiles({ name: 'reference.pdf', mimeType: 'application/pdf',
    buffer: readFileSync(process.env.ATTACHMENTS_NATIVE_PDF!) });
  await expect(page.getByRole('button', { name: 'Remove reference.pdf' })).toBeVisible();
  expect(starts).toEqual([]);
  await box.fill('What is the document verification code in the attached PDF?');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByText(process.env.ATTACHMENTS_NATIVE_EXPECTED!, { exact: true })).toBeVisible();
  await expect(page.getByText('Saved', { exact: true })).toBeVisible();
  expect(starts).toHaveLength(1);
  expect(starts[0].attachment_refs).toHaveLength(2);
  await page.screenshot({ path: info.outputPath('pdf-answered-from-actual-text.png'), fullPage: true });
});
