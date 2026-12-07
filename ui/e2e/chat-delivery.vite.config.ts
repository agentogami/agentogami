import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';

// 05.53 browser tests: the chat page is served by Vite, and the public channel's routes go to the real host.
const api = process.env.CHAT_E2E_API ?? 'http://127.0.0.1:8000';
export default mergeConfig(base, {
  cacheDir: join(tmpdir(), `b0553/vite-cache-${process.env.CHAT_E2E_PORT ?? 'x'}`),
  server: { proxy: { '/widget': api, '/api': api, '/v1': api } },
});
