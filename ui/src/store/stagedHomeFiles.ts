import { useEffect, useState } from 'react';
import { getApiAuthRevision } from '../api/client';

let heldFiles: File[] = [];
let heldRevision = getApiAuthRevision();
/** What the person took out themselves: no offer whose message named it asks for it again. */
let removed: string[] = [];
const EVENT = 'agentogami:staged-home-files';

function changed() { window.dispatchEvent(new Event(EVENT)); }

/** A name as the host keeps it beside a message (`home_conversation.file_label`), but for its length. */
const asLabel = (name: string) => name.replace(/(?![\u200c\u200d])[\p{C}\p{Z}]/gu, ' ').replace(/ {2,}/g, ' ').replace(/"/g, "'").trim();
/** Whether the host's `label` is the file `name`: a long name has "…" for its middle there. */
function isLabelOf(label: string, name: string): boolean {
  const full = asLabel(name), cut = label.lastIndexOf('…');
  return full === label || cut > 0 && full.length > label.length && full.startsWith(label.slice(0, cut)) && full.endsWith(label.slice(cut + 1));
}

function syncRevision() {
  const rev = getApiAuthRevision();
  if (rev !== heldRevision) {
    heldFiles = []; removed = [];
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
  removed = removed.filter(name => !added.some(file => file.name === name));
  changed();
}

export function removeHomeFile(file: File) {
  syncRevision();
  heldFiles = heldFiles.filter(held => held !== file);
  removed = [...removed, file.name];
  changed();
}

/** The files among `named` (what the message behind one offer was sent with) that this page does not hold, unless the person took them out. */
export function missingHomeFiles(named: readonly string[]): readonly string[] {
  syncRevision();
  const known = [...heldFiles.map(file => file.name), ...removed];
  return named.filter(label => !known.some(name => isLabelOf(label, name)));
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
