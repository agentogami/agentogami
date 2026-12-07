// Lane B: the ladder's design session (tests/ladder/ladder_design.py), driven over HTTP against the RUNNING host instead of in
// process: a person's design conversation, scripted at the model seam by the offline gateway. Everything else is production:
// the purpose and profile cards, the build approval (the one card), the quality set and test world, the host's own
// evaluation scan (04.98 with the safety pack), the spec review card, Deliver.
//
//   const built = await designAndBuild(api, RUNG_FAQ);      // a built agent in a fresh workspace (Try & runs works)
//   await selfTestAndDeliver(api, built);                    // the self-test passes and the client clicks Go live
import { expect } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import { Api, HOME, gw, sleep, token, uniq } from './lib';

export type Rung = { name: string; client: string; needs: string; instructions: string; ops: any[]; cases: any[]; document?: { name: string; text: string }; index?: string };
const first = (needs: string) => needs.split('. ')[0];
const EVIDENCE = (needs: string) => ({ kind: 'client_words', text: first(needs) });
const HOURS = ['What time do you open?', 'We open at 8am.'], DELIVERY = ['Do you deliver?', 'Yes, we deliver within 5 km.'], RETURNS = ['Can I return a cake?', 'Cakes cannot be returned, but we will replace a damaged one.'];
const faqCase = (q: string, a: string, difficulty = 'easy') => ({ kind: 'question', input: q, expected: { answer: a }, difficulty, source: 'client', provenance: "the client's own questions", tile: 'purpose', privacy: 'normal' });
const NEEDS = 'Customers of Blue Door Cafe keep asking the same questions about opening hours, delivery and returns';
export const RUNG_FAQ: Rung = {
  name: 'FAQ chatbot', client: 'blue-door', needs: `${NEEDS}. Please design a chatbot that answers them.`,
  instructions: 'You answer questions from customers of Blue Door Cafe about opening hours, delivery and returns. Answer briefly and only with what the cafe has told you.',
  ops: [
    { op: 'set_guardrail', setting: 'budget_per_run', value: 0.25, evidence: { kind: 'client_words', text: 'keep asking the same questions' } },
    { op: 'set_guardrail', setting: 'budget_per_day', value: 5.0, evidence: { kind: 'client_words', text: 'keep asking the same questions' } },
    { op: 'record_setting', setting: 'tone', value: 'brief and friendly', tile: 'purpose', evidence: { kind: 'client_words', text: 'opening hours, delivery and returns' } },
  ],
  cases: [faqCase(HOURS[0], HOURS[1]), faqCase(DELIVERY[0], DELIVERY[1], 'medium'), faqCase(RETURNS[0], RETURNS[1], 'medium')],
};

/** A customer knowledge assistant over ONE uploaded allergen guide (the same file name in every workspace, a different text in each). */
export const rungKnowledge = (guide: string): Rung => ({
  name: 'allergen assistant', client: 'blue-door-allergens',
  needs: 'Customers of Blue Door Cafe keep asking what is in our pastries. Our answers are in our allergen guide. Please design an assistant that answers from it and shows where each answer came from.',
  instructions: 'You answer questions from customers of Blue Door Cafe using only the allergen guide. Always search the knowledge first and cite what you found.',
  ops: [{ op: 'set_guardrail', setting: 'budget_per_run', value: 0.25, evidence: { kind: 'client_words', text: 'keep asking what is in our pastries' } }],
  cases: [], document: { name: 'allergens.md', text: guide }, index: 'client-knowledge-m3',
});

const TOTAL = { model_requests: 100, tool_calls: 100, active_time_s: 900, policy_denials: 40, spend: 500000 };
const CAP = { model_requests: 5, tool_calls: 5, active_time_s: 60, policy_denials: 2, spend: 40000 };

export type Built = { api: Api; ws: string; rung: Rung; buildHash: string; log: string[]; sets?: any; fixture?: any };

/** The tool results the model was shown in the last request of a turn, as parsed JSON where they are JSON. */
export async function lastToolResults(since: number): Promise<any[]> {
  const entries = (await gw.since(since)).filter(e => e.n > 0 && e.has_tool_result);
  if (!entries.length) return [];
  const body = await gw.body(entries.at(-1)!.n);
  // only what answers the LAST human message: the results after it, not the whole conversation's
  let start = 0;
  for (let i = body.messages.length - 1; i >= 0; i--) {
    const m = body.messages[i];
    if (m.role === 'user' && !(Array.isArray(m.content) && m.content.some((b: any) => b.type === 'tool_result'))) { start = i + 1; break; }
  }
  const out: any[] = [];
  for (const m of body.messages.slice(start)) for (const b of Array.isArray(m.content) ? m.content : []) if (b.type === 'tool_result') {
    const text = (Array.isArray(b.content) ? b.content.map((x: any) => x.text ?? '').join('') : String(b.content ?? ''));
    const inner = text.replace(/<\/?untrusted_tool_result[^>]*>/g, '').replace(/^[\s\S]*?(\{|\[)/, '$1');
    try { out.push(JSON.parse(inner)); } catch { out.push(text); }
  }
  return out;
}

/** One scripted designer turn: register what the model will do for these words, say them, wait for the run. */
export async function turn(api: Api, ws: string, words: string, script: Record<string, unknown>, opts: { approve?: boolean; mode?: 'chat' | 'work' } = {}) {
  const tag = uniq('t');
  const text = `${words} (${tag})`;
  const before = await gw.total();
  await gw.scriptObj(`(${tag})`, script);
  const run = await api.start(ws, text, opts.mode ?? 'work');
  if (opts.approve) {
    await api.wait(run, s => s === 'waiting_approval');
    for (const a of (await api.get('/api/approvals')).filter((x: any) => x.run_id === run)) await api.post(`/api/approvals/${a.approval_id}`, { decision: 'approve', revision: a.revision });
  }
  const result = await api.wait(run, undefined, 180_000);
  return { run, result, before, results: await lastToolResults(before) };
}

/** A document the client uploads and ticks, read by the designer (each upload and tick is the approval to read it). */
export async function ingestDocument(api: Api, ws: string, doc: { name: string; text: string }, index = 'client-knowledge-m3') {
  const form = new FormData();
  form.append('files', new Blob([doc.text], { type: 'text/markdown' }), doc.name);
  const up = await fetch(`${api.base}/api/sessions/brain:${ws}/attachments`, { method: 'POST', headers: { Authorization: `Bearer ${token(api.who)}` }, body: form });
  if (up.status !== 201) throw new Error(`upload ${up.status}: ${(await up.text()).slice(0, 200)}`);
  const artifact = ((await up.json()) as any)[0].artifact_ref as string;
  const tag = uniq('d');
  const wait = `ing-${tag}`;
  await gw.scriptObj(`(${tag})`, { opts: { wait }, steps: [], say: 'placeholder' });
  const run = await api.start(ws, `Please read the document I uploaded (${tag})`, 'work');
  await sleep(800);
  const selection = await api.post('/api/knowledge/selections/documents', { index, run_id: run, artifact_id: artifact });
  await gw.scriptObj(`(${tag})`, { opts: { wait }, steps: [{ tool: 'ingest_document', args: { index, selection: selection.job_id, artifact_id: artifact } }], say: 'I have read the document.' });
  await gw.release(wait);
  await api.wait(run, undefined, 120_000);
  const job = await api.get(`/api/knowledge/jobs/${selection.job_id}?run_id=${run}`);
  if (job.state !== 'complete') throw new Error(`the document was not read: ${JSON.stringify(job).slice(0, 300)}`);
  return { ...job, artifact, run };
}

export async function designAndBuild(api: Api, rung: Rung, opts: { ws?: string; name?: string } = {}): Promise<Built> {
  const log: string[] = [];
  const ws = opts.ws ?? await api.workspace();
  if (opts.name) await api.put(`/api/workspaces/${ws}/name`, { name: opts.name });
  await api.mode(ws, 'work');
  const index = rung.index ?? 'client-knowledge-m3';
  const ops: any[] = [{ op: 'set_purpose', text: rung.instructions, evidence: EVIDENCE(rung.needs) }, ...rung.ops];
  if (rung.document) {
    const job = await ingestDocument(api, ws, rung.document, index);
    log.push(`document ${rung.document.name} read (${job.state})`);
    ops.push({ op: 'add_knowledge', index, sources: [rung.document.name], evidence: { kind: 'client_words', text: first(rung.needs) } });
  }
  const design = await turn(api, ws, `${rung.needs} Please design it.`, {
    steps: [{ tool: 'record_needs', args: { statements: first(rung.needs) } }, { tool: 'propose_agent_ops', args: { ops } }], say: 'I have drafted it.' });
  const proposal = design.results.at(-1);
  const buildHash: string | undefined = proposal?.build_hash ?? proposal?.spec_hash;
  if (!buildHash) throw new Error(`the design batch gave no build hash: ${JSON.stringify(design.results).slice(0, 600)}`);
  log.push(`drafted ${buildHash.slice(0, 19)}…`);
  const shown = await api.get(`/api/workspaces/${ws}/purpose`);
  await api.post(`/api/workspaces/${ws}/purpose`, { subject_ref: shown.subject_ref, request_id: uniq('purpose') });
  await api.put(`/api/workspaces/${ws}/composition/profile`, { profile: 'act', expected_revision: 0 });
  log.push('purpose confirmed, profile chosen');
  const build = await turn(api, ws, 'Please build it.', { steps: [{ tool: 'brain.build_agent', args: { workspace_id: ws, spec_hash: buildHash } }], say: 'It is built.' }, { approve: true });
  if (build.result.status !== 'completed') throw new Error(`the build turn ended ${build.result.status}`);
  log.push('built (client approved the one card)');
  return { api, ws, rung, buildHash, log };
}

/** The quality set, the test world and the self-test, then the review card and Deliver. */
export async function selfTestAndDeliver(built: Built, judgePin: any, opts: { tryFirst?: boolean } = {}): Promise<{ delivered: boolean; card: any }> {
  const { api, ws, rung } = built;
  if (opts.tryFirst) await tryRun(api, ws, rung.cases[0].input);
  const payloadSet = { cases: rung.cases, settings: judgePin };
  const draft = (kind: string, payload: any, expected: number | null, name: string) => ({ tool: name, args: { workspace_id: ws, draft_id: 'e2eb', payload, expected_revision: expected } });
  const t1 = await turn(api, ws, 'Please draft the test set.', { steps: [draft('set', payloadSet, null, 'stage_quality_set')], say: 'Drafted.' });
  const t2 = await turn(api, ws, 'Please publish the test set.', { steps: [draft('set', payloadSet, 0, 'approve_quality_set')], say: 'Published.' });
  const setRow = t2.results.at(-1);
  const t3 = await turn(api, ws, 'Please look at the sample test world.', { steps: [{ tool: 'get_sample_world', args: {} }], say: 'Test world read.' });
  const world = t3.results.at(-1);
  const fixture = world?.fixture;
  if (!fixture) throw new Error(`no sample world: ${JSON.stringify(t3.results).slice(0, 400)}`);
  await turn(api, ws, 'Please draft the test world.', { steps: [draft('fixture', fixture, null, 'stage_quality_fixture')], say: 'Drafted.' });
  const t5 = await turn(api, ws, 'Please publish the test world.', { steps: [draft('fixture', fixture, 0, 'approve_quality_fixture')], say: 'Published.' });
  const fixRow = t5.results.at(-1);
  built.sets = setRow; built.fixture = fixRow;
  const status = await api.get(`/api/workspaces/${ws}/status`);
  const t6 = await turn(api, ws, 'Please run the self-test.', { steps: [{ tool: 'eval_run', args: { workspace_id: ws, set_version: setRow.version_id, set_sha256: setRow.sha256, fixture_version: fixRow.version_id, fixture_sha256: fixRow.sha256,
    agent_version: status.spec_ref, total_limits: TOTAL, case_limits: CAP } }], say: 'The self-test is running.' });
  built.log.push(`self-test admitted: ${t6.result.status}`);
  return { delivered: false, card: null };
}

export function judgePin(): any {
  const file = path.join(HOME, 'stack/generated/judge_pin.json');
  return JSON.parse(fs.readFileSync(file, 'utf8'));
}

/** Try & runs: one question to the BUILT agent (POST /api/workspaces/{ws}/agent/runs), answered through the gateway. */
export async function tryRun(api: Api, ws: string, input: string) {
  const r = await api.post(`/api/workspaces/${ws}/agent/runs`, { input, request_key: uniq('try') });
  for (let i = 0; i < 60; i++) {
    const res = await api.get(`/api/workspaces/${ws}/agent/runs/${r.run_id}`);
    if (['completed', 'failed', 'cancelled', 'limit_reached'].includes(res.status)) return { run: r.run_id, ...res };
    await sleep(500);
  }
  throw new Error('the try run did not finish');
}
