import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: '../build/item0527-vite-cache', server: {
  proxy: { '/api': process.env.VIEWS_BASE || 'http://127.0.0.1:1' },
} });
