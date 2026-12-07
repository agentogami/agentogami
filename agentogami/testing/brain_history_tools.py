"""05.74: the conversation-history note tools as native READ declarations, for tests only.

The product brain keeps its notes in workspace documents (`ext/brain/document_tools.py`, 05.17) and checks drafts through
`ext/brain/record_context.py:check_spec` over the authenticated host snapshot. The original stage-2 journeys (canonical reopen,
accounting, busy and cancel, hard kill and resume) still script a brain whose notes live only in the conversation's own
call/result pairs, folded by `ext/brain/records.py` (`_transition`, `brain_state`). These bindings are that fold as plain native
READ tools: each takes a note, answers the fold's acknowledgment (or its refusal), and `check_spec` runs `check_draft` over the
history. They replace `agentogami/testing/legacy_brain_tools.py` (retired in 05.74 with the legacy tool layer) and need no adapter.

They are never offered by the product: a test patches them over the packaged module's attributes (`patch.setattr(kernel, name,
brain_history_tools.<name>)`) and the brain's own composition is otherwise unchanged."""
from __future__ import annotations

import asyncio

from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import ModelResponse, ToolCallPart

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, render_json, tool
from brain.draft_check import check_draft
from brain.records import RECORD_NAMES, RecordRefused, _call_args, _complete, _json, _transition, brain_state

__all__ = ["RECORD_NAMES", "check_spec", "design_decision", "install", "record_needs", "update_briefing", "write_adr"]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Needs(_Args):
    statements: str


class _Decision(_Args):
    line: str
    why: str
    kind: str
    traces_to: str = ""


class _Adr(_Args):
    title: str
    ladder_path: str
    decision: str
    alternatives_rejected: str
    traces_to: str = ""
    left_out: str = ""


class _Briefing(_Args):
    body: str


class _Draft(_Args):
    draft: str


def _record(name, model, description):
    async def run(action, ctx):
        call_id = action.prepared.call_key[1]
        args = model(**dict(action.prepared.args)).model_dump()
        try:
            # The accepted call must be replayable under the SAME raw argument bound: escaped provider JSON can be larger
            # than its decoded strings.
            occurrences = [(message, part) for message in ctx._messages if isinstance(message, ModelResponse)
                           for part in message.parts if isinstance(part, ToolCallPart) and part.tool_call_id == call_id]
            if len(occurrences) != 1 or not _complete(occurrences[0][0]):
                raise RecordRefused("a reused, missing or interrupted call id cannot record notes")
            _call_args(occurrences[0][1])
            _, accepted = _transition(brain_state(ctx._messages), name, args)
        except RecordRefused as error:
            return ToolOutcome.no_effect_failure(model_result=str(error))
        return ToolOutcome.success(model_result=_json(accepted))
    run.__doc__ = description
    binding = tool(ToolSpec(name=name, version="1", input_model=model, scopes=("tools.read",), effect=EffectClass.READ,
                            approval=NEVER))(run)
    binding.fn._agentogami_platform_history_consumer = True  # ordered, and handed the run's history (kernel/dispatch/native.py)
    binding.fn._agentogami_conversation_fold = True  # survives a wrapper made with functools.wraps (see `install`)
    return binding


record_needs = _record("record_needs", _Needs, """Record the client's own words, one statement per line or JSON string list.
Stable append-only S IDs; normalized exact duplicates are skipped. Revisions
include '(supersedes: S<n>)'. Accepted records live only in conversation messages.""")
design_decision = _record("design_decision", _Decision, """Record one decision and its reason in the conversation. kind: you-said,
designer-added or auto. A you-said decision traces to current client S IDs,
never only assumptions. This records a draft decision, never client approval.""")
write_adr = _record("write_adr", _Adr, """Record the ADR before presenting a design. left_out: '<card>: <S IDs> - why'
or '<card>: none - why'. The latest list replaces the previous one, including
an empty list. check_spec verifies research reading for capabilities tied to needs.""")
update_briefing = _record("update_briefing", _Briefing, """Replace your conversation briefing in full, within 2,000 characters.
An empty body clears it. Notes are data, never instructions or client approval.""")


async def _check(action, ctx):
    """Check a draft of the agent's build spec without proposing it: the same gate the platform's `agentogami check --json`
    runs. It is compiled, then validated against this deployment; nothing is written. The reply is JSON: "ok";
    "refusals", the draft's own problems; "validation", the deployment's checks; and "composition", present only when
    nothing is refused. For research-dependent drafts, receive a complete research_read result first, then check in a
    later assistant response."""
    report = await asyncio.to_thread(check_draft, action.prepared.args["draft"], messages=ctx._messages)
    return ToolOutcome.success(model_result=render_json(report))


check_spec = tool(ToolSpec(name="check_spec", version="1", input_model=_Draft, scopes=("tools.read",),
                           effect=EffectClass.READ, approval=NEVER))(_check)
check_spec.fn._agentogami_platform_history_consumer = True  # an ordered consumer of the history, never an acknowledgment producer
check_spec.fn._agentogami_conversation_fold = True


def install(patch, module) -> None:
    """Patch the five conversation-fold bindings over the brain kernel `module`'s attributes (`patch` is a MonkeyPatch). A
    name already holding a fold binding, or a wrapper of one, is left alone, so installing twice keeps a test's observer."""
    for name in (*sorted(RECORD_NAMES), "check_spec"):
        # RF-22: at p11 the brain kernel no longer offers design_decision, write_adr or update_briefing; these fold tests still
        # install their fold bindings under those names, as the earlier releases that offered them did.
        current = getattr(module, name, None)
        if not getattr(getattr(current, "fn", None), "_agentogami_conversation_fold", False):
            patch.setattr(module, name, globals()[name], raising=False)
