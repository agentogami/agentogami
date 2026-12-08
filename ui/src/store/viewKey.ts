/** 05.27: the browser-storage key of one viewer's Simple or Advanced choice. Pure, so a test can compute it.
 * Per viewer: it carries a short fingerprint of the sign-in token, which this browser already stores in clear. */
// FNV-1a, 32 bit. A label for the key, not a security boundary.
function fingerprint(text: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < text.length; index++) hash = Math.imul(hash ^ text.charCodeAt(index), 0x01000193) >>> 0;
  return hash.toString(16);
}

export const viewStoragePrefix = 'agentogami:view:';
export const viewStorageKey = (token: string): string => `${viewStoragePrefix}${token ? fingerprint(token) : 'local'}`;
