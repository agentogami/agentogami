import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';

// P39 browser test: the chat page is served by Vite and every call of the public channel is answered by the test.
export default mergeConfig(base, { cacheDir: join(tmpdir(), `p39/vite-cache-${process.env.CHAT_SOURCES_PORT ?? 'x'}`) });
