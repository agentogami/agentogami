import { defineConfig } from '@playwright/test';
import home from './named-home.playwright.config';
// Agent page track: the screenshot tour (e2e/agent-page-shots.spec.ts). Evidence only; the named-home mock server. Not in the fixture run.
export default defineConfig({ ...home, testMatch: 'agent-page-shots.spec.ts', timeout: 120_000, outputDir: '../build/agent-page-shots-results' });
