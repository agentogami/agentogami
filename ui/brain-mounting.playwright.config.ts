import { defineConfig } from '@playwright/test';
import base from './agent-page.playwright.config';
export default defineConfig({ ...base, testMatch: 'brain-mounting.spec.ts',
  outputDir: '../build/brain-mounting/browser' });
