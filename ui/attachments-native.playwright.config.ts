import base from './attachments.playwright.config';
import { defineConfig } from '@playwright/test';
export default defineConfig({ ...base, testMatch: 'attachments-native.spec.ts', timeout: 60000,
  outputDir: '../build/item0536-evidence/native-browser' });
