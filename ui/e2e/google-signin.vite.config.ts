import { mergeConfig } from 'vite';
import base from '../vite.config';
// the host is answered at the network edge by the spec; nothing may reach a real backend.
export default mergeConfig(base, { cacheDir: '../build/google-signin-vite-cache', server: {
  proxy: { '/api': 'http://127.0.0.1:1' },
} });
