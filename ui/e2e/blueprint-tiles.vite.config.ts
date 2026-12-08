import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: '../build/item0526-tiles-vite-cache', server: {
  proxy: { '/api': process.env.BLUEPRINT_TILES_BASE || 'http://127.0.0.1:1' },
} });
