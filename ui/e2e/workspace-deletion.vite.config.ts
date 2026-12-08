import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: join(tmpdir(), `d272/vite-cache-${process.env.WORKSPACE_DELETION_UI_PORT ?? 'x'}`) });
