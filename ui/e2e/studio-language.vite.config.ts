import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: join(tmpdir(), `b0557/vite-cache-lang-${process.env.STUDIO_LANGUAGE_PORT ?? 'x'}`) });
