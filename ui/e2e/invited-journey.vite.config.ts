import { mergeConfig } from 'vite';
import base from '../vite.config';
// A built page and `vite preview`, no dev server: this host has no inotify room for a watcher over the source tree.
const proxy = { '/api': process.env.INVITED_BASE || 'http://127.0.0.1:1' };
export default mergeConfig(base, { cacheDir: '../build/invited-journey-vite-cache', build: { outDir: '../build/invited-journey-dist', emptyOutDir: true },
  preview: { proxy } });
