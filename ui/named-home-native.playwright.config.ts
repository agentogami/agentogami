import { defineConfig } from '@playwright/test';
import home from './named-home.playwright.config';
export default defineConfig({ ...home, testMatch: 'named-home-native.spec.ts',
  outputDir: '../build/item0524-evidence/native-browser' });
