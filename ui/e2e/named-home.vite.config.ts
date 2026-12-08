import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: '../build/item0524-vite-cache', server: {
  proxy: { '/api': process.env.HOME_NATIVE_BASE || 'http://127.0.0.1:1' },
} });
