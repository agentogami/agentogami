import { fileURLToPath } from 'node:url';
import { mergeConfig, type Plugin } from 'vite';
import billing from './billing.vite.config';

// The Studio extension journeys (e2e/extensions.spec.ts): STUDIO_EXTENSIONS=sample serves Studio with the sample registry of
// e2e/fixtures/extensions in place of src/extensions/{index,messages}.ts, the way a build that adds screens replaces them.
const swap: Record<string, string> = {
  [fileURLToPath(new URL('../src/extensions/index.ts', import.meta.url))]: fileURLToPath(new URL('./fixtures/extensions/index.tsx', import.meta.url)),
  [fileURLToPath(new URL('../src/extensions/messages.ts', import.meta.url))]: fileURLToPath(new URL('./fixtures/extensions/messages.ts', import.meta.url)),
};
const sample: Plugin = {
  name: 'sample-extensions', enforce: 'pre',
  async resolveId(source, importer, options) {
    if (!importer || !source.includes('extensions')) return null;
    const resolved = await this.resolve(source, importer, { ...options, skipSelf: true });
    return resolved && swap[resolved.id] ? swap[resolved.id] : null;
  },
};
const on = process.env.STUDIO_EXTENSIONS === 'sample';
export default mergeConfig(billing, { cacheDir: on ? '.cache/extensions-vite' : '.cache/billing-vite', plugins: on ? [sample] : [] });
