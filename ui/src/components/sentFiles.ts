/** The names shown under a message sent on the try-out page: the attached files it carried (the ones the host had taken, `catalog`), by
 * the name the host kept, in the order they were attached, at most `MAX_SHOWN` (the public chat page shows at most as many). */
export const MAX_SHOWN = 8;

/** The attachment refs a message carried, read back from memory: only well-formed refs (32 hex digits), at most `MAX_REFS`. */
export const MAX_REFS = 8;
export function keptRefs(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((ref): ref is string => typeof ref === 'string' && /^[0-9a-f]{32}$/.test(ref)).slice(0, MAX_REFS) : [];
}

export function sentFileNames(entries: ReadonlyArray<{ id: string; name: string; catalog?: { name?: string } }>, ids: readonly string[]): string[] {
  return entries.filter(entry => entry.catalog && ids.includes(entry.id))
    .map(entry => typeof entry.catalog?.name === 'string' && entry.catalog.name ? entry.catalog.name : entry.name).slice(0, MAX_SHOWN);
}
