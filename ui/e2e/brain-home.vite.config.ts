import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: '../build/bf6-vite-cache', server: {
  proxy: { '/api': process.env.BRAIN_HOME_BASE || 'http://127.0.0.1:1' },
} });
