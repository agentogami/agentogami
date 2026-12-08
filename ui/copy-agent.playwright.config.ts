import { defineConfig } from '@playwright/test';
import home from './named-home.playwright.config';
export default defineConfig({ ...home, testMatch: ['copy-agent.spec.ts'], outputDir: '../build/copy-agent-evidence/browser' });
