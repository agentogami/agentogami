import { mergeConfig } from 'vite';
import base from '../vite.config';
//  / spec B7: the billing journeys mock /api in the browser (page.route), so the proxy target is never reached.
export default mergeConfig(base, { cacheDir: '.cache/billing-vite', server: { watch: null, proxy: { '/api': { target: 'http://127.0.0.1:9' } } } });
