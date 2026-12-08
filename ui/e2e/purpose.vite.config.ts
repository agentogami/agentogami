import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: '../.tmp-0537-vite-cache', server: {
  proxy: { '/api': process.env.PURPOSE_NATIVE_BASE || 'http://127.0.0.1:1' },
} });
