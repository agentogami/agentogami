import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: '.cache/operator-area-vite',
  server: { proxy: { '/api': { target: process.env.OPERATOR_NATIVE_BASE || 'http://127.0.0.1:8193' } } } });
