import { defineConfig } from '@playwright/test';
import reconnect from './reconnect.playwright.config';
export default defineConfig({ ...reconnect, testMatch: 'native-reconnect.spec.ts',
  outputDir: '../build/item0535/native-browser' });
