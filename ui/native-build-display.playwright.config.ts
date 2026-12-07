import { defineConfig } from '@playwright/test';
import studio from './native-studio.playwright.config';
export default defineConfig({ ...studio, testMatch: 'native-approvals.spec.ts',
  outputDir: '../build/item0516-evidence/build-display-browser' });
