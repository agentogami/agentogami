import { useEffect, useState } from 'react';
import { getApiAuthRevision } from '../api/client';

let heldFiles: File[] = [];
let heldRevision = getApiAuthRevision();
const EVENT = 'agentogami:staged-home-files';

function syncRevision() {
  const rev = getApiAuthRevision();
  if (rev !== heldRevision) {
    heldFiles = [];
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
  window.dispatchEvent(new Event(EVENT));
}

export function clearStagedHomeFiles() {
  syncRevision();
  if (heldFiles.length === 0) return;
  heldFiles = [];
  window.dispatchEvent(new Event(EVENT));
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
  window.dispatchEvent(new Event(EVENT));
}

export function takeStagedHomeFiles(): File[] {
  syncRevision();
  if (heldFiles.length === 0) return [];
  const out = heldFiles;
  heldFiles = [];
  window.dispatchEvent(new Event(EVENT));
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
