import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: '.cache/task-control-vite' });
