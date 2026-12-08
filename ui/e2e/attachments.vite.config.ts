import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, {
  cacheDir: join(tmpdir(), 'b0536/vite-cache'),
  server: { proxy: { '/api': process.env.ATTACHMENTS_NATIVE_BASE || 'http://127.0.0.1:1' } },
});
