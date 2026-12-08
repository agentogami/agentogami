import { defineConfig } from '@playwright/test';
import studio from './native-studio.playwright.config';
export default defineConfig({ ...studio, testMatch: 'native-studio-host.spec.ts',
  outputDir: '../build/item0516-evidence/native-browser' });
