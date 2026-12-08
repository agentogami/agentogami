import { defineConfig } from '@playwright/test';
import operator from './operator-area.playwright.config';
export default defineConfig({ ...operator, testMatch: 'operator-area-native.spec.ts',
  outputDir: '../build/item0529-evidence/native-browser' });
