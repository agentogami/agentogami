import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: join(tmpdir(), 'b0535/vite-cache'),
  server: { proxy: { '/api': process.env.STUDIO_NATIVE_BASE || 'http://127.0.0.1:1' } },
});
