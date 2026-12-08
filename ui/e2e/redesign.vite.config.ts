import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: join(tmpdir(), `redesign-ui/vite-cache-${process.env.REDESIGN_PORT ?? 'x'}`) });
