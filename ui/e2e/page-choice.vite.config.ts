import { mergeConfig } from 'vite';
import base from '../vite.config';
// The file watcher polls, so the run needs no inotify watches (a busy server can be out of them: ENOSPC), as console.vite.config.ts.
export default mergeConfig(base, { cacheDir: '../build/page-choice-vite-cache', server: { watch: { usePolling: true, interval: 1000 } } });
