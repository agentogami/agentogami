import { mergeConfig } from 'vite';
import base from '../vite.config';
// every answer comes from the spec at the network edge; nothing may reach a real backend.
export default mergeConfig(base, { cacheDir: '../build/final-pass-vite-cache', server: {
  proxy: { '/api': 'http://127.0.0.1:1' },   // not /agents: Studio's own /agents/... routes are pages
} });
