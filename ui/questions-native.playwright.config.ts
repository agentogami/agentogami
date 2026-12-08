import { defineConfig } from '@playwright/test';
import questions from './questions.playwright.config';

export default defineConfig({ ...questions, testMatch: 'questions-native.spec.ts',
  outputDir: '../.tmp-0515-fix-native-browser' });
