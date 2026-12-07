/** The upload's display name is the file's name with its spaces collapsed (the host does the same): two names are the same
 * when they differ only in case, spacing or Unicode form. Only a suggestion: the host resolves the source by its id. */
const nameKey = (name: string) => name.normalize('NFC').split(/\s+/).filter(Boolean).join(' ').toLowerCase();
export const sameName = (a: string, b: string) => nameKey(a) === nameKey(b);

/** The documents a new upload may REPLACE: the same name, in the index the upload goes into. The host resolves `replaces` only inside that
 * index (`hosts/knowledge.py` `_own_source`), so a document of the legacy index (read before the bge-m3 switch) is never offered:
 * the upload simply goes into the current index. A host that does not say which index holds a source is taken to mean the current one. */
export const replaceable = <T extends { kind: string; source: string; index?: string }>(sources: readonly T[], index: string, fileName: string): T[] =>
  sources.filter(source => source.kind === 'document' && (source.index || index) === index && sameName(source.source, fileName));
