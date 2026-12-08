/** The legacy /v1 stop vocabulary, kept only to label old run frames and the admin event feed (05.72). It is
 * presentation, not a wire contract: kernel statuses and limit reasons are generated (api/generated.ts) and
 * labelled by RUN_LABELS and LIMIT_LABELS below. */
type StopReason = "done" | "budget" | "max_turns" | "error" | "interrupted";
type LegacyRun = {
  stop_reason: StopReason;
  partial: boolean;
  final_text: string;
  status: string | null;
  committed: boolean | null;
};

/** Product UX spec 05 section 4; design sections 7.1, 7.6 and 7.7.
 * Presentation keys only: contracts.py owns RunStatus/LimitReason; T05.11 checks
 * these tables against those enums. Generated wire types belong to 05.12.
 */
// Ported from hermes-agent@0a374d167 agent/turn_explainers.py:_EXIT_REASON_EXPLANATIONS (table pattern only).
// Labels are agentogami's spec, rather than Hermes's exit reasons.
export const RUN_LABELS: Record<string, { text: string; bg: string; terminal: boolean }> = {
  admitted: { text: "Working", bg: "var(--surface-3)", terminal: false },
  running: { text: "Working", bg: "var(--surface-3)", terminal: false },
  waiting_approval: { text: "Waiting for approval", bg: "var(--warning-soft)", terminal: false },
  interrupted: { text: "Interrupted: resume, or send new input", bg: "var(--warning-soft)", terminal: false },
  needs_reconciliation: { text: "Needs review: an action's outcome is unknown", bg: "var(--warning-soft)", terminal: false },
  completed: { text: "Done", bg: "var(--success-soft)", terminal: true },
  limit_reached: { text: "Stopped: reason unavailable", bg: "var(--warning-soft)", terminal: true },
  failed: { text: "Failed", bg: "var(--destructive-soft)", terminal: true },
  cancelled: { text: "Stopped by you", bg: "var(--surface-3)", terminal: true },
};

export const LIMIT_LABELS: Record<string, string> = {
  budget: "budget limit",
  model_requests: "model request limit",
  tool_calls: "tool call limit",
  active_time: "active time limit",
  deadline: "deadline reached",
  depth: "delegation depth limit",
  context: "context limit",
  denials: "policy denial limit",
  no_progress: "no progress",
};

/** Presentation arguments, not a second wire contract. Call with the host's
 * status/reason and preserve JSON output without coercing or dropping it. */
export function runOutcome(status: string, {
  reason = null, output = null, partial = null, unresolvedOperations = [], source = "local",
}: {
  reason?: string | null;
  output?: unknown;
  partial?: unknown;
  unresolvedOperations?: readonly string[];
  source?: "local" | "stream" | "result_get";
} = {}) {
  const label = Object.hasOwn(RUN_LABELS, status) ? RUN_LABELS[status] : {
    text: `Unknown run status: ${status}`, bg: "var(--warning-soft)", terminal: false,
  };
  const text = status === "limit_reached" && reason
    ? `Stopped: ${Object.hasOwn(LIMIT_LABELS, reason) ? LIMIT_LABELS[reason] : reason}`
    : label.text;
  return {
    ...label, text,
    content: status === "completed" ? output : (partial ?? output),
    unresolvedOperations,
    saved: source === "result_get" && label.terminal,
  };
}

/** Explicit /v1 compatibility boundary until 05.12/13/16. A legacy stop
 * reason is not evidence of a kernel RunStatus or of a terminal GET result. */
export const STOP_BANNER: Record<StopReason, { text: string; bg: string }> = {
  done: { text: "Done — finished normally", bg: "var(--success-soft)" },
  budget: { text: "Stopped at a budget limit — partial answer", bg: "var(--warning-soft)" },
  max_turns: { text: "Turn limit reached — partial answer", bg: "var(--warning-soft)" },
  interrupted: { text: "Stopped — the work up to the stop", bg: "var(--surface-3)" },
  error: { text: "Something failed — partial work", bg: "var(--destructive-soft)" },
};

export function saveFailed(run: Pick<LegacyRun, "committed" | "status">): boolean {
  return run.committed === false || run.status === "save_failed";
}

export function legacyOutcome(run: Pick<LegacyRun, "stop_reason" | "final_text">) {
  const label = Object.hasOwn(STOP_BANNER, run.stop_reason) ? STOP_BANNER[run.stop_reason] : {
    text: `Unknown stop reason: ${run.stop_reason}`, bg: "var(--warning-soft)",
  };
  return { ...label, content: run.final_text, saved: false };
}

export function legacyTurnNotes(run: LegacyRun): string[] {
  const notes: string[] = [];
  if (run.stop_reason !== "done") notes.push(legacyOutcome(run).text);
  else if (run.partial) notes.push("Partial answer");
  if (saveFailed(run)) notes.push("Save failed — this answer was NOT stored");
  return notes;
}

/** Admin's current event payload is untyped. Only display supplied facts;
 * a workspace stage or residency flag is never interpreted as a run status.
 * Events cannot establish Saved, including terminal status events. */
export function eventOutcome(data: Record<string, unknown>) {
  if (typeof data.stop_reason === "string") {
    const reason = data.stop_reason;
    const label = Object.hasOwn(STOP_BANNER, reason) ? STOP_BANNER[reason as StopReason] : {
      text: `Unknown stop reason: ${reason}`, bg: "var(--warning-soft)",
    };
    return { ...label, content: data.final_text, saved: false, unresolvedOperations: [] };
  }
  if (typeof data.status !== "string") return null;
  return runOutcome(data.status, {
    reason: typeof data.limit_reason === "string" ? data.limit_reason : null,
    output: data.output, partial: data.partial, source: "stream",
    unresolvedOperations: Array.isArray(data.unresolved_operations)
      ? data.unresolved_operations.filter((id): id is string => typeof id === "string") : [],
  });
}
