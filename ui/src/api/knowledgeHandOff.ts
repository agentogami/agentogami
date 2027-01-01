/** The attached documents of a design message that go into the agent's knowledge: which ones, and their selections once the message is a run.
 * Used by Talk (the tick "Add to my agent's knowledge") and by the first message of an agent made from Home. */
import { replaceable } from '../components/knowledgeReplace';
import { selectDocument } from './knowledgeCardsClient';
import { documentSourceId, type HeldDocuments } from './unreadDocs';

export type NamedFile = { name: string; ref: string };
/** `knowledge`: the attached documents to add; their selections are posted once the run that carries them is admitted (the same order as the
 * Documents card in Advanced › Files: the run starts, then each selection names that run). */
export type KnowledgeHandOff = { index: string; documents: readonly NamedFile[] };

/** The files the tick may add by itself: pdf, docx, txt and md. A CSV can carry columns to keep internal (P69) and the Documents card in Advanced › Files asks about
 * them; JSON is refused by the document reader; a file named like a source the agent already has (P70) needs the replace choice. */
const KNOWLEDGE_TYPES = /\.(pdf|docx|txt|md)$/i;
export type LeftOut = { name: string; why: 'csv' | 'json' | 'same' };
export function splitForKnowledge(files: readonly NamedFile[], sources: readonly { kind: string; source: string; index?: string }[], index: string) {
  const add: NamedFile[] = [], left: LeftOut[] = [];
  for (const file of files) {
    if (/\.csv$/i.test(file.name)) left.push({ name: file.name, why: 'csv' });
    else if (/\.json$/i.test(file.name)) left.push({ name: file.name, why: 'json' });
    else if (!KNOWLEDGE_TYPES.test(file.name)) left.push({ name: file.name, why: 'json' });
    else if (replaceable(sources, index, file.name).length > 0) left.push({ name: file.name, why: 'same' });
    else add.push(file);
  }
  return { add, left };
}

/** One selection per document, for the run that carries them (the host issues it; the designer reads exactly that document), all in one round
 * trip: a failed one is named while the others stand. `held` has only the ones the host stored: a document whose selection failed was never
 * handed over. */
export async function selectForRun(workspaceId: string, chosen: KnowledgeHandOff, runId: string): Promise<{ held: HeldDocuments; failed: string[] }> {
  const settled = await Promise.allSettled(chosen.documents.map(item => selectDocument(chosen.index, runId, item.ref)));
  const stored = chosen.documents.filter((_, position) => settled[position].status === 'fulfilled');
  return {
    held: { runId, index: chosen.index, documents: await Promise.all(stored.map(async item => ({ name: item.name, ref: item.ref, sourceId: await documentSourceId(workspaceId, item.ref) }))) },
    failed: chosen.documents.filter((_, position) => settled[position].status === 'rejected').map(item => item.name),
  };
}
