import { defineConfig } from '@playwright/test';
import operator from './operator-area-native.playwright.config';

export default defineConfig({ ...operator,
  grep: /T05.10 native restore/,
  outputDir: '../build/item0510-evidence/native-restore',
  use: { ...operator.use, baseURL: 'http://127.0.0.1:5194' },
  webServer: {
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5194 --strictPort --config e2e/operator-area.vite.config.ts',
    url: 'http://127.0.0.1:5194', reuseExistingServer: false,
  },
});
