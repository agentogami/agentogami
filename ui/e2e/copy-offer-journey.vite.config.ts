import { mergeConfig } from 'vite';
import base from '../vite.config';
// As invited-journey.vite.config.ts: a built page and `vite preview`, no watcher over the source tree.
const proxy = { '/api': process.env.INVITED_BASE || 'http://127.0.0.1:1' };
export default mergeConfig(base, { cacheDir: '../build/copy-offer-journey-vite-cache', build: { outDir: '../build/copy-offer-journey-dist', emptyOutDir: true },
  preview: { proxy } });
