import { useEffect, useState } from 'react';
import { getApiAuthRevision, homeFilesKey } from '../api/client';

let heldFiles: File[] = [];
let heldRevision = getApiAuthRevision();
/** The names of files this tab held before its page was loaded again: the files themselves went with that page. */
let lost: string[] = recallNames();
/** What the person took out themselves: no message that named it asks for it again. */
let removed: string[] = [];
const EVENT = 'agentogami:staged-home-files';

function recallNames(): string[] {
  try {
    const kept: unknown = JSON.parse(sessionStorage.getItem(homeFilesKey) ?? '[]');
    return Array.isArray(kept) ? kept.filter((name): name is string => typeof name === 'string') : [];
  } catch { return []; }
}

/** Only the names are kept, in this tab, so a page loaded again knows what it no longer holds. */
function changed() {
  const names = [...new Set([...lost, ...heldFiles.map(file => file.name)])];
  try {
    if (names.length > 0) sessionStorage.setItem(homeFilesKey, JSON.stringify(names));
    else sessionStorage.removeItem(homeFilesKey);
  } catch { /* optional */ }
  window.dispatchEvent(new Event(EVENT));
}

function syncRevision() {
  const rev = getApiAuthRevision();
  if (rev !== heldRevision) {
    heldFiles = []; lost = []; removed = [];
    heldRevision = rev;
  }
}

export function stageHomeFiles(incoming: readonly File[]) {
  syncRevision();
  if (incoming.length === 0) return;
  const existing = new Set(heldFiles.map(file => `${file.name}:${file.size}:${file.lastModified}`));
  const added = incoming.filter(file => !existing.has(`${file.name}:${file.size}:${file.lastModified}`));
  if (added.length === 0) return;
  heldFiles = [...heldFiles, ...added];
  const back = (name: string) => added.some(file => file.name === name);
  lost = lost.filter(name => !back(name)); removed = removed.filter(name => !back(name));
  changed();
}

export function removeHomeFile(file: File) {
  syncRevision();
  heldFiles = heldFiles.filter(held => held !== file);
  removed = [...removed, file.name];
  changed();
}

/** The files a start would go without although the person attached them: what this tab held before its page was loaded again, or, in a page
 * that holds nothing, what the message behind the offer said it carried (`named`). */
export function missingHomeFiles(named: readonly string[]): readonly string[] {
  syncRevision();
  return lost.length > 0 ? lost : heldFiles.length > 0 ? [] : named.filter(name => !removed.includes(name));
}

/** The person goes on without them. */
export function forgetMissingHomeFiles() {
  if (lost.length === 0) return;
  lost = [];
  changed();
}

/** The files carried now, read at the moment they are sent. */
export function stagedHomeFiles(): readonly File[] {
  syncRevision();
  return heldFiles;
}

/** Exactly these files have gone with a message; one added meanwhile stays. */
export function unstageHomeFiles(sent: readonly File[]) {
  syncRevision();
  const left = heldFiles.filter(file => !sent.includes(file));
  if (left.length === heldFiles.length) return;
  heldFiles = left;
  changed();
}

export function takeStagedHomeFiles(): File[] {
  syncRevision();
  if (heldFiles.length === 0) return [];
  const out = heldFiles;
  heldFiles = [];
  changed();
  return out;
}

export function useStagedHomeFiles(revision: number): readonly File[] {
  const [, setTick] = useState(0);
  useEffect(() => {
    syncRevision();
    setTick(value => value + 1);
  }, [revision]);
  useEffect(() => {
    const onUpdate = () => setTick(value => value + 1);
    window.addEventListener(EVENT, onUpdate);
    return () => window.removeEventListener(EVENT, onUpdate);
  }, []);
  syncRevision();
  return heldFiles;
}
