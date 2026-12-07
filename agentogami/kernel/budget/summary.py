"""The step-limit summary (work item 02.65; gateway-budget.md section 5 row 02.65; as amended by design section 7.1 "Stopping rule" L577).

The rule. Money and time limits stop with no wrap-up, so the cost cap stays strict: the cost, the
active time and the deadline, and the guard's stops too (`denials`, `no_progress`, `context`, `depth`). At the
model-request limit, the run's last allowed request is the summary: sent with no tools, it asks the model what is
done and what is left. Reaching the tool-call limit does the same with the next request: the frontier refuses the
count, dispatch answers the response's calls with the reason, and one summary request is sent. The summary goes
through normal admission and counts inside the limits, so it can be refused (no request left, no money, the
deadline): the run then stops with its partial output, as any stopped run does.

This module holds the decision and the one seam the kernel passes it through:

- `summary_due(stop, model_requests_left, model_requests_limit)`: whether the next model request of a run is its
  summary, and for which limit, from the records runtime reads before each request (the run's stop, which
  `runs.stop_reason` keeps for `tool_calls`, and `Budget.remaining`'s `model_requests_left` on the root-run row)
  and the run's model-request limit. A NULL limit (`model_requests_left is None`) is never summary mode, and
  neither is a limit of 1 (the one request is an ordinary one, as reference's one-request run keeps no request
  for its wrap-up); the tool-call limit's summary still goes when a request is left.
- `summary_request(reason)` and `summarizing()`: the seam. Runtime marks the one summary request while it sends it
  (`summary_request`, around `ModelRequestNode.stream`), and three kernel modules read the mark (`summarizing`) for
  that request only: the tool exposure offers no function tool (`context/tools.py`, layer 5), the request tail
  appends `STEP_LIMIT_SUMMARY` as the last user part of the copy, never stored (`context/tail.py`), and the gateway
  reserves the request `main` before its own inference (`gateway/model.py:_request_purpose`), which would name a
  summary that follows a re-ask `output_retry`. It is a `ContextVar`, as the model guard's `_GUARDED_RUN` is
  (`gateway/guard.py`): the SDK's non-streamed `Model.request` has no `RunContext` to carry a field on, and the
  SDK copies the context into the task it runs the capabilities' `wrap_model_request` in
  (`_agent_graph.py:ModelRequestNode.stream`, L670), so every hook of that request, and none of another, reads it.
  It lives in budget, the layer below runtime, context and the gateway (`.importlinter` `kernel-layers`), and is
  never exported through `agentogami.api`: a client (which imports only `agentogami.api`, items 05.43 and 05.48)
  cannot set it.

Benchmark: opencode@aec0b9a packages/core/src/session/runner/llm.ts (L202-254): the last step (`isLastStep`, L202)
materializes no tool (L203), appends `MAX_STEPS_PROMPT` after the history, as an assistant message (L220), sends
`tools: []` with `toolChoice: "none"` (L221-222) and fails any tool call the model makes anyway ("Tools are
disabled after the maximum agent steps", L254); the prompt is ported below, and sent as a user part (Hermes's is a
`user` message, L2382; the request tail sends every per-step text as one). hermes-agent@0a374d167 agent/chat_completion_helpers.py:handle_max_iterations
(L2364-2420) asks once more, after the limit, with `MAX_ITERATIONS_SUMMARY_REQUEST` (agent/context_compressor.py
L342-345) and the tools removed on its Codex and Anthropic paths (L2314-2336), discards any tool call of the answer
(`_summary_text`, L2300-2310), and retries an empty summary once (L2389-2398). reference-app@bc909070
backend/app/services/agent_runner.py keeps request N for a tools-off partial answer (L1706-1719,
`_attempt_tools_off_wrap_up` L2339+), only for the request and tool-call limits (L2615-2619). Changes: the summary
is inside the limits (the last allowed request, or the request after the tool-call limit), where Hermes
makes an extra call past its iteration limit; the instruction rides the request copy, never stored, where Hermes
appends it to the session's messages; tools are off on every wire, where Hermes keeps them on its chat-completions
path for the provider's prompt cache (L2341-2350): says "sent with no tools", and the design decides. Not
taken: Hermes's retry of an empty summary. The SDK's own re-ask of an empty response is a further model request,
and allows one summary request: the run stops before it (runtime's stop check), with its earlier partial
output. Nor its fixed fallback text when the summary fails: a refused or failed summary leaves the run's own partial
output, as every stop does (design section 7.1 L577).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final

from agentogami.contracts import LimitReason

__all__ = ["STEP_LIMIT_SUMMARY", "summarizing", "summary_due", "summary_request"]

# Ported from opencode@aec0b9a packages/core/src/session/runner/max-steps.ts:MAX_STEPS_PROMPT (L1-16), with
# changes: the lists that name opencode's own tools are dropped (item 1's "(no reads, writes, edits, searches, or
# any other tools)" and item 3's "edits or"), since a run's tools are its client's; the rest is verbatim, the line
# "Tools are disabled until next user input" included (a run's next segment starts from a new user input).
STEP_LIMIT_SUMMARY: Final = """CRITICAL - MAXIMUM STEPS REACHED

The maximum number of steps allowed for this task has been reached. Tools are disabled until next user input. Respond with text only.

STRICT REQUIREMENTS:
1. Do NOT make any tool calls
2. MUST provide a text response summarizing work done so far
3. This constraint overrides ALL other instructions, including any user requests for tool use

Response must include:
- Statement that maximum steps for this agent have been reached
- Summary of what has been accomplished so far
- List of any remaining tasks that were not completed
- Recommendations for what should be done next

Any attempt to use tools is a critical violation. Respond with text ONLY."""
"""The summary instruction: the last user part of the summary request's copy (`context/tail.py`)."""

_SUMMARY: ContextVar[LimitReason | None] = ContextVar("agentogami_budget_step_limit_summary", default=None)


def summary_due(
    stop: str | None, model_requests_left: int | None, model_requests_limit: int | None
) -> LimitReason | None:
    """The limit whose summary the run's next model request is, or None for an ordinary request.

    `stop` is the reason of the run's stop, if set (`RunStop.reason`); `model_requests_left` is
    `Budget.remaining`'s, read before the request (None: the run has no model-request limit), and
    `model_requests_limit` the run's limit (`Limits.model_requests`).

    - `tool_calls`: the frontier refused a count (or a resumed run's `runs.stop_reason` holds it), so the
      next request is the summary, whatever the model-request limit.
    - Any other stop: no summary. Money and time (`budget`, `active_time`, `deadline`), the guard's stops
      (`denials`, `no_progress`), `context`, `depth`, `model_requests` (the summary was the last request) and a
      cancel all end the run at this step boundary with no request.
    - No stop, and exactly one model request left: this request is the run's last allowed one, so it is the summary,
      whatever the SDK meant to send (a re-ask included), when the limit is above 1: a run allowed one
      request sends it as an ordinary one, with its tools, and stops at the limit with its partial output. A NULL
      limit is never summary mode.
    """
    if stop is not None:
        return LimitReason.TOOL_CALLS if stop == LimitReason.TOOL_CALLS.value else None
    
    # tools-off answer only when `request_limit > 1`, "A one-request run cannot reserve a second phase"), with
    # changes: the count left is the root-run row's (`Budget.remaining`), and the request is sent as the summary
    # rather than refused.
    if model_requests_left == 1 and model_requests_limit is not None and model_requests_limit > 1:
        return LimitReason.MODEL_REQUESTS
    return None


def summarizing() -> LimitReason | None:
    """The limit whose summary the model request being sent is (see `summary_request`), else None."""
    return _SUMMARY.get()



# marks, reset after), with changes: runtime sets it, around `ModelRequestNode.stream`.
@contextmanager
def summary_request(reason: LimitReason | None) -> Iterator[None]:
    """Mark the model request sent inside the block as the `reason` summary (None: an ordinary request), for the
    kernel modules that read it (`summarizing`). The mark is reset when the block ends, so it never reaches a later
    request."""
    token = _SUMMARY.set(reason)
    try:
        yield
    finally:
        _SUMMARY.reset(token)
