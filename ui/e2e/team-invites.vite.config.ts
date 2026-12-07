import { mergeConfig } from 'vite';
import base from '../vite.config';
// A built page and `vite preview` (no watcher), its /api sent to the host the Python test started.
const proxy = { '/api': process.env.TEAM_BASE || 'http://127.0.0.1:1' };
export default mergeConfig(base, { cacheDir: '../build/team-invites-vite-cache', build: { outDir: '../build/team-invites-dist', emptyOutDir: true },
  preview: { proxy } });
