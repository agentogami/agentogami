import { defineConfig } from '@playwright/test';
import home from './named-home.playwright.config';
export default defineConfig({ ...home, testMatch: ['agent-page.spec.ts', 'agent-page-brainfirst.spec.ts'],
  outputDir: '../build/item0525-evidence/browser' });
