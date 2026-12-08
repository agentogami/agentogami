import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { mergeConfig } from 'vite';
import base from '../vite.config';

//  browser tests: the chat page is served by Vite and every call of the public channel is answered by the test.
export default mergeConfig(base, { cacheDir: join(tmpdir(), `d522/vite-cache-${process.env.CHAT_PROGRESS_PORT ?? 'x'}`) });
