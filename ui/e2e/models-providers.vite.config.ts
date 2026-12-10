import { mergeConfig } from 'vite';
import base from '../vite.config';
// The models journeys answer /api in the browser (page.route), so the proxy target is never reached.
export default mergeConfig(base, { cacheDir: '.cache/models-providers-vite', server: { watch: null, proxy: { '/api': { target: 'http://127.0.0.1:9' } } } });
