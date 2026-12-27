/** Studio redesign slice 6: what the mock hosts answer for `GET /api/workspaces/{id}/next`, projected from the reads they already
 * mock exactly as the real host projects its records (`agentogami/hosts/agent_next.py`, pinned by `tests/hosts/test_agent_next.py`): the
 * review card, the live view, the committed build's number, the designer's latest run, the page choice and the sources read. */
type Json = Record<string, unknown>;
export type NextReads = { review?: unknown; live?: unknown; version?: number | null; run?: Json | null; pageChoice?: unknown; read?: number | null;
  /** The approval rows the host holds (`GET /api/approvals`): the run waits on the build card only when one of its approvals is `brain.build_agent`. */
  approvals?: unknown[] };

const TERMINAL = new Set(['completed', 'failed', 'cancelled', 'limit_reached']);
const TROUBLE = new Set(['failed', 'limit_reached', 'needs_reconciliation', 'interrupted']);
const LIMITS = new Set(['budget', 'model_requests', 'tool_calls', 'active_time', 'deadline', 'depth', 'context', 'denials', 'no_progress']);
const number = (value: unknown) => { const found = typeof value === 'string' ? /^v?(\d{1,9})$/.exec(value) : null; return found ? Number(found[1]) : null; };
const object = (value: unknown): Json | null => value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Json : null;

export function nextOf(workspace: string, reads: NextReads): Json {
  const card = object(reads.review);
  const spec = object(card?.spec);
  const approval = object(card?.approval), deliver = object(card?.deliver);
  const phases = Array.isArray(card?.phases) ? card!.phases as Json[] : [];
  const approved = approval?.approved === true;
  const version = reads.version ?? null;
  const outOfDate = phases.some(item => ['design', 'build'].includes(String(item.phase)) && item.status === 'out_of_date');
  const waits = Array.isArray(reads.run?.pending_approvals) && (reads.run!.pending_approvals as unknown[]).length > 0;
  const working = ['admitted', 'running'].includes(String(reads.run?.status)) && !waits;
  const built = card && spec ? { version, approved, approvable: card.can_approve === true && !approved, can_go_live: deliver?.available === true,
    clicked: deliver?.clicked === true, test: card.test ?? { state: 'none', passed: null, of: null }, self_test: card.self_test ?? null,
    improving: card.improving === true || (outOfDate && working), changed: outOfDate && card.improving !== true && !working } : null;
  const sources = Array.isArray(card?.sources) ? card!.sources as Json[] : [];
  // as the host's key_of: a saved key (not tested yet) is not asked for again
  const pending = sources.find(item => item.kind === 'connection' && item.state === 'pending' && item.saved !== true);
  const view = built ? object(reads.live) : null;
  const live = view && view.configured === true ? (() => {
    const shown = (value: unknown) => { const n = object(value)?.number; return typeof n === 'number' ? n : number(object(value)?.version); };
    const own = shown(view.version);
    const again = view.status !== 'live' && view.again === true;
    const earlier = again || (view.status !== 'live' && object(view.still_serving) !== null && view.still_serving !== undefined);
    return { status: view.local === true && view.status === 'live' ? 'not_live' : view.status, current: view.current === true,
      version: own ?? (view.status === 'live' && view.current === true ? version : null), can_start: view.can_start === true,
      still_serving: earlier ? shown(again ? view.version : view.still_serving) : null, earlier_answers: earlier,
      again: again ? (view.refresh ? 'refresh' : 'start') : null,
      // as the host's live_of says where to talk to a live agent
      ...(() => {
        const serving = earlier || (view.status === 'live' && view.local !== true);
        const talk = !serving ? null : view.team_chat === 'ready' ? 'team'
          : view.public_link === 'on' && typeof view.chat_url === 'string' ? 'public' : view.public_link === 'off' ? 'public-off' : null;
        return { talk, chat_url: talk === 'public' ? view.chat_url : null };
      })() };
  })() : null;
  const choice = object(reads.pageChoice);
  const result = reads.run ?? null;
  const status = result ? String(result.status) : null;
  const run = result && status ? { run_id: String(result.run_id), status,
    approval: !TERMINAL.has(status) && Array.isArray(result.pending_approvals) && result.pending_approvals.length > 0,
    build_card: !TERMINAL.has(status) && Array.isArray(result.pending_approvals) && (reads.approvals ?? []).some(row => {
      const item = object(row);
      return item !== null && item.tool === 'brain.build_agent' && (result.pending_approvals as unknown[]).includes(item.approval_id);
    }),
    question: status === 'completed' && object(result.output) !== null && 'questions' in (result.output as Json),
    // the run's own fixed limit reason, only for a run that stopped at a limit (the host's `run_of`)
    expired: result.expired ?? null,   // a card nobody answered in time, as the host reads it from the card's row
    limit: status === 'limit_reached' && typeof result.limit_reason === 'string' && LIMITS.has(result.limit_reason) ? result.limit_reason : null } : null;
  const open: string[] = [];
  if (run?.approval) open.push('build');
  if (run?.question) open.push('question');
  if (pending) open.push('key');
  const pages = choice && choice.selection == null ? { ticked: choice.brain_pick, total: choice.total } : null;
  if (pages) open.push('pages');
  if (run && TROUBLE.has(run.status) && !run.expired) open.push('trouble');
  if (built && !built.clicked && (built.can_go_live || built.approvable)) open.push(live?.status === 'live' && !live.current ? 'version' : 'golive');
  else if (built?.clicked && live?.status === 'failed') open.push('golive');   // a stopped agent asks for nothing
  return { workspace_id: workspace, key: pending ? (pending.service ?? pending.key) : null, pages, read: reads.read ?? null, run, built, live,
    live_off: Boolean(view && view.configured === false), open_cards: open };
}
