import { defineConfig } from '@playwright/test';

//  / spec B7: Studio's billing journeys (pricing, checkout redirect, out-of-credits dialog, referral, affiliate, admin Billing tabs, both
// themes). The backend is MOCKED in the browser (e2e/billing-fixtures.ts); run: npm run test:e2e -- --config billing.playwright.config.ts
// BILLING_E2E_PREVIEW=1 serves a production build from an isolated folder instead of the dev server: use it where the machine has no free
// file watchers (ENOSPC/EMFILE from vite's dev server). Nothing else writes to that folder, so no watched server sees the build.
const preview = process.env.BILLING_E2E_PREVIEW === '1';
const out = '../build/billing-studio-dist';
export default defineConfig({
  testDir: './e2e', testMatch: ['billing.spec.ts'], workers: 1, timeout: 60_000,
  reporter: [['list']], outputDir: '../build/billing-studio-evidence/browser',
  use: { baseURL: 'http://127.0.0.1:5251', trace: 'retain-on-failure', actionTimeout: 5000 },
  webServer: {
    command: preview
      ? `node node_modules/vite/bin/vite.js build --outDir ${out} --emptyOutDir && node node_modules/vite/bin/vite.js preview --host 127.0.0.1 --port 5251 --strictPort --outDir ${out}`
      : 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5251 --strictPort --config e2e/billing.vite.config.ts',
    url: 'http://127.0.0.1:5251', reuseExistingServer: false, timeout: 240_000,
  },
});
