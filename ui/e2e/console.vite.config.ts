import { mergeConfig } from 'vite';
import base from '../vite.config';
// Docker feature step 6: the owner console's browser checks (console.spec.ts answers the host at the network edge; a dev run
// sets CONSOLE_API_URL to a local appliance). Own vite cache; the file watcher polls, so the run needs no inotify watches. The
// proxy keeps the page's Host header (`changeOrigin: false`): the owner routes refuse a change whose Origin is not the Host.
const target = process.env.CONSOLE_API_URL || 'http://127.0.0.1:1';
export default mergeConfig(base, {
  cacheDir: '../build/appliance-console-vite-cache',
  server: {
    watch: { usePolling: true, interval: 1000 },
    proxy: { '/api': { target, changeOrigin: false }, '/widget': { target, changeOrigin: false } },
  },
});
