import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { api, ApiFixError, getApiAuthRevision, uploadEachAttachment } from '../api/client';
import { homeClient } from '../api/homeClient';
import { designerClient } from '../api/designerClient';
import { readKnowledge } from '../api/knowledgeCardsClient';
import { selectForRun, splitForKnowledge, type KnowledgeHandOff, type NamedFile } from '../api/knowledgeHandOff';
import { rememberSent, rememberSentFiles, rememberSentNames } from '../api/sentMemory';
import { saveHeld, unreadKey } from '../api/unreadDocs';
import { rememberBrief } from './startBrief';
import type { StartBody } from '../api/generated';
import { fileRefusal, useAttachmentLimit } from '../components/AttachmentComposer';
import { useHostText } from '../components/hostPhrases';
import { isAuthFailure } from '../components/SignInNeeded';
import { answeredByPaymentDialog } from '../components/paymentRefusal';
import { authIdentity } from '../hooks/useAuth';
import { useText } from '../i18n';
import { missingHomeFiles, stagedHomeFiles, unstageHomeFiles, useStagedHomeFiles } from '../store/stagedHomeFiles';

/** Studio redesign slice 7 (plan section 2.1, "Start building (Home)"): the brain's `start_build` card at Home. The person's click
 * on it is the ONLY thing in Studio that creates an agent: it creates the workspace (`POST /api/workspaces`), sends the card's brief as
 * the person's first message in that agent's own conversation (the designer's run, the same start the old `/new` page made on Send) and
 * opens Talk on that run. Rendering a card, a typed message and the brain's own turn create nothing.
 *
 * Moved from the old `/new` page (AgentsHome, BF.6) with its guarantees: one attempt per card keeps its exact input and request key, so a
 * retry never starts a second run (I10); a creation whose outcome is unknown is never retried blindly (it could make a second agent), the
 * person chooses the agent to send the brief to instead (`recover`); a refused or missing sign-in says so and creates nothing more.
 *
 * The files carried on Home go with that first message: they are uploaded to the new agent's conversation before it is sent, so the Brain's
 * first run reads them. A file that cannot go stops the send and says why; the message never leaves without it. Nor does it when the message
 * behind this offer was sent with a file the page no longer holds (`missing`): the person attaches it again or says to start without it. */
type Attempt = { key: string; brief: string; typed: string; requestKey: string; workspaceId: string | null; sessionId: string | null; creationUnknown: boolean;
  /** The files that are up, so another press sends only the missing ones. */
  uploaded: Map<File, NamedFile>;
  /** The missing files the person chose to start without. */
  without: readonly string[];
  /** Made once, when every file is up; from then on a retry sends exactly this. */
  message?: { body: StartBody; files: readonly File[]; knowledge: KnowledgeHandOff | null } };
/** `files`: a file could not go and the same press would fail again; `upload`: an upload that another press may finish; `missing`: a file the
 * person attached is no longer here. */
export type BuildProblem = 'create' | 'start' | 'refused' | 'signin' | 'files' | 'upload' | 'missing';

const STARTED = 'agentogami.startBuild.';
/** The agent a card already made, in this browser (a per-viewer convenience: an old card then opens that agent instead of making another). */
export function startedAgent(key: string): string | null {
  try { const value = localStorage.getItem(STARTED + key); return value && /^ws_[0-9a-f]{12}$/.test(value) ? value : null; } catch { return null; }
}
function rememberStarted(key: string, workspaceId: string) {
  try { localStorage.setItem(STARTED + key, workspaceId); } catch { /* optional: the card stays a button */ }
}
export const talkPath = (workspaceId: string) => `/workspaces/${encodeURIComponent(workspaceId)}/agent/design`;

export type StartBuild = {
  /** Create the agent from the card `key` (message id and place) and send `brief` as the person's first message there. `carried`: the files
   * the message behind the card was sent with. */
  start: (key: string, brief: string, typed?: string, carried?: readonly string[]) => void;
  /** Start the card that asked for a `missing` file without it. */
  startWithout: () => void;
  /** Send the same attempt again (same input, same request key) after an unconfirmed start. */
  retry: () => void;
  /** After a creation whose outcome is unknown: send the brief to an agent the person chose. */
  recover: (workspaceId: string) => void;
  busyKey: string;
  /** `why`: the reason a file could not go ('files', 'upload'), or the names of the `missing` ones. */
  problem: { key: string; kind: BuildProblem; why?: string; many?: boolean } | null;
  recovering: boolean;
  started: (key: string) => string | null;
};

export function useStartBuild(revision: number, onCreatedUnknown: () => void): StartBuild {
  const navigate = useNavigate();
  const t = useText();
  const host = useHostText();
  const staged = useStagedHomeFiles(revision);
  const maxFiles = useAttachmentLimit(revision, staged.length > 0);
  const [busyKey, setBusyKey] = useState('');
  const [problem, setProblem] = useState<StartBuild['problem']>(null);
  const [recovering, setRecovering] = useState(false);
  const [, setMade] = useState(0);   // a card that made its agent redraws as "Open this agent"
  const attempt = useRef<Attempt | null>(null);
  const asked = useRef<{ key: string; brief: string; typed: string; missing: readonly string[] } | null>(null);   // the card that said a file is missing
  const inFlight = useRef(false);
  const alive = useRef(true);
  const uploads = useRef<AbortController | null>(null);
  useEffect(() => { alive.current = true; return () => { alive.current = false; uploads.current?.abort(); }; }, []);
  const current = () => alive.current && revision === getApiAuthRevision();
  // What was said about the files was about the ones that were in the box then.
  useEffect(() => { setProblem(held => held && ['files', 'upload', 'missing'].includes(held.kind) ? null : held); }, [staged]);

  /** Why the files carried now cannot go, in words, before anything is created or sent; null when they can. Home checks a file when it is
   * attached, so this is for what changed since (the number the account may attach). */
  function filesRefused(): { kind: 'files'; why: string } | null {
    const bad = stagedHomeFiles().flatMap(file => { const refusal = fileRefusal(file); return refusal ? [t(refusal, { name: file.name })] : []; });
    if (bad.length > 0) return { kind: 'files', why: bad.join(' ') };
    return stagedHomeFiles().length > maxFiles ? { kind: 'files', why: t('attach.tooMany', { n: maxFiles }) } : null;
  }
  /** Upload what is carried and not up yet; the reason when one could not go. A file added or removed meanwhile counts as the box shows it. */
  async function uploadCarried(held: Attempt): Promise<{ kind: 'files' | 'upload'; why: string } | null> {
    for (;;) {
      const missing = stagedHomeFiles().filter(file => !held.uploaded.has(file));
      const refused = filesRefused();
      if (refused || missing.length === 0) return refused;
      const failures: string[] = [];
      let final = false;   // the host read a file and will not take it: pressing again cannot help
      const controller = uploads.current = new AbortController();
      await uploadEachAttachment(held.sessionId!, missing, controller.signal, (position, result) => {
        const { name } = missing[position];
        if ('catalog' in result) held.uploaded.set(missing[position], { name: result.catalog.name, ref: result.catalog.artifact_ref });
        else {
          final ||= result.error instanceof ApiFixError && [400, 413, 415, 422].includes(result.error.status);
          failures.push(result.error instanceof ApiFixError ? t('attach.failedFile', { name, why: host.phrase(result.error.message) }) : t('homeChat.actions.fileUnconfirmed', { name }));
        }
      });
      if (failures.length > 0) return { kind: final ? 'files' : 'upload', why: failures.join(' ') };
    }
  }
  /** The first message: the brief and the files that are up. Documents are added to the agent's knowledge as in Talk: Studio's sentence stands
   * after the brief and each document's selection follows the run. Without a knowledge index (or when it cannot be read) the files still go. */
  async function compose(held: Attempt): Promise<NonNullable<Attempt['message']>> {
    const files = [...stagedHomeFiles()];
    const named = files.map(file => held.uploaded.get(file)!);
    const knowledge = named.length === 0 ? null : await readKnowledge(held.workspaceId!).catch(() => null);
    const documents = knowledge?.available ? splitForKnowledge(named, knowledge.sources, knowledge.index).add : [];
    const without = missingHomeFiles(held.without);   // one that came back meanwhile goes along
    // One line, however much it says: the host and Talk know the brief by it (`is_start_of`, `isBrief`)
    const cue = [documents.length === 0 ? '' : documents.length === 1 ? t('knowledge.handoff.document') : t('knowledge.handoff.documents', { n: documents.length }),
      without.length > 0 ? t('homeChat.actions.startingWithout', { names: without.join(', ') }) : ''].filter(Boolean).join(' ');
    const input = cue ? `${held.brief}\n${cue}` : held.brief;
    // The brief is the Brain's text (`platform_text`), never the person's words, unless it is exactly what they typed; the cue is Studio's
    const platformText = held.typed.trim() === held.brief.trim() ? cue : input;
    return { files, knowledge: knowledge && documents.length > 0 ? { index: knowledge.index, documents } : null,
      body: { input, ...(platformText ? { platform_text: platformText } : {}), request_key: held.requestKey,
        ...(named.length > 0 ? { attachment_refs: [...new Set(named.map(file => file.ref))] } : {}) } };
  }

  async function transmit(message: Attempt) {
    if (inFlight.current || message.creationUnknown) return;
    const refused = message.message ? null : filesRefused();
    if (refused) { setProblem({ key: message.key, ...refused }); return; }
    inFlight.current = true; setBusyKey(message.key); setProblem(null);
    try {
      if (!message.workspaceId) {
        try {
          const created = await homeClient.create();
          if (!current()) return;
          if (!/^ws_[0-9a-f]{12}$/.test(created.workspace_id)) throw new Error('Unconfirmed creation');
          message.workspaceId = created.workspace_id;
          message.sessionId = `brain:${created.workspace_id}`;
          rememberStarted(message.key, created.workspace_id);
          setMade(value => value + 1);
        } catch (failure) {
          if (!current()) return;
          if (isAuthFailure(failure)) { attempt.current = null; setProblem({ key: message.key, kind: 'signin' }); }
          else if (failure instanceof ApiFixError && [403, 413, 415, 422].includes(failure.status)) {
            attempt.current = null; setProblem({ key: message.key, kind: 'refused' });
          } else {
            message.creationUnknown = true; setRecovering(true); setProblem({ key: message.key, kind: 'create' }); onCreatedUnknown();
          }
          return;
        }
      }
      if (!message.sessionId) {   // recovery into an agent the person chose: its current conversation, resolved once
        const history = await designerClient.history(message.workspaceId);
        if (!current()) return;
        message.sessionId = history.sessionId;
      }
      rememberBrief(message.workspaceId, { brief: message.brief, typed: message.typed });   // Talk shows the person's words as theirs
      const mode = await api.sessionMode(message.workspaceId, message.sessionId);
      if (!current()) return;
      if (mode.session_id !== message.sessionId) throw new Error('Mode unavailable');
      if (!message.message) {
        const failed = await uploadCarried(message);
        if (!current()) return;
        if (failed) { setProblem({ key: message.key, ...failed }); return; }
        message.message = await compose(message);
        if (!current()) return;
      }
      const { body, files, knowledge } = message.message;
      const admitted = await designerClient.start(message.sessionId, body);
      if (revision !== getApiAuthRevision()) return;
      if (typeof admitted.run_id !== 'string' || !admitted.run_id) throw new Error('Unconfirmed admission');
      attempt.current = null;
      unstageHomeFiles(files);
      rememberSent(admitted.run_id, body.input);   // D9: Talk shows this first message at once
      rememberSentFiles(admitted.run_id, body.attachment_refs ?? []);
      rememberSentNames(admitted.run_id, files.map(file => message.uploaded.get(file)!.name));
      let notAdded = '';
      if (knowledge) {
        const { held, failed } = await selectForRun(message.workspaceId, knowledge, admitted.run_id);
        if (revision !== getApiAuthRevision()) return;
        saveHeld(unreadKey(message.workspaceId, authIdentity()), held);   // Talk offers to read what the Brain did not
        notAdded = failed.join(', ');
      }
      if (!current()) return;   // the person left Home meanwhile: the message and its files are with the new agent
      navigate(`${talkPath(message.workspaceId)}?brain_run=${encodeURIComponent(admitted.run_id)}`, notAdded ? { state: { notAdded } } : undefined);
    } catch (failure) {
      // 402: the payment dialog has the server's sentence; the card stays pressable and sends the same attempt again.
      if (current() && !answeredByPaymentDialog(failure)) setProblem({ key: message.key, kind: 'start' });
    } finally { inFlight.current = false; if (current()) setBusyKey(''); }
  }

  function start(key: string, brief: string, typed = '', carried: readonly string[] = []) {
    if (inFlight.current || recovering || !brief.trim()) return;
    // The same card pressed again after an unconfirmed start sends the same attempt (same workspace, same request key).
    if (attempt.current?.key === key) { void transmit(attempt.current); return; }
    const missing = missingHomeFiles(carried);
    // Asked once: what the person then put in the box is their answer, whatever its name.
    if (missing.length > 0 && !(asked.current?.key === key && stagedHomeFiles().length > 0)) {
      asked.current = { key, brief, typed, missing };
      setProblem({ key, kind: 'missing', why: missing.join(', '), many: missing.length > 1 });
      return;
    }
    begin(key, brief, typed);
  }
  function startWithout() { if (asked.current) begin(asked.current.key, asked.current.brief, asked.current.typed, asked.current.missing); }
  function begin(key: string, brief: string, typed: string, without: readonly string[] = []) {
    if (inFlight.current || recovering) return;
    asked.current = null;
    attempt.current = { key, brief, typed, requestKey: crypto.randomUUID(), workspaceId: null, sessionId: null, creationUnknown: false, uploaded: new Map(), without };
    void transmit(attempt.current);
  }
  function retry() { if (attempt.current && !inFlight.current) void transmit(attempt.current); }
  function recover(workspaceId: string) {
    const held = attempt.current;
    if (inFlight.current || !held?.creationUnknown) return;
    held.workspaceId = workspaceId; held.sessionId = null; held.creationUnknown = false;
    rememberStarted(held.key, workspaceId);
    setRecovering(false);
    void transmit(held);
  }
  // A card whose agent is made but whose first message has not gone keeps its button: a link would open an agent that was told nothing.
  return { start, startWithout, retry, recover, busyKey, problem, recovering, started: key => attempt.current?.key === key ? null : startedAgent(key) };
}
