import { defineConfig } from '@playwright/test';
import base from './agent-page.playwright.config';
export default defineConfig({ ...base, testMatch: 'agent-page-native.spec.ts',
  outputDir: '../build/item0525-evidence/native-browser' });
