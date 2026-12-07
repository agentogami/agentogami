import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';
export default mergeConfig(base, { cacheDir: join(tmpdir(), `b0556/vite-cache-${process.env.CREDENTIAL_HELP_PORT ?? 'x'}`) });
