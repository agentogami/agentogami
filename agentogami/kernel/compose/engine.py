"""The one place a kernel agent is built (design section 4.1 L225, L238-239; section 4.6 L363-367; I1
L522; spec 01 App. A.2 G1-G15; work item 02.90).

`build_engine` builds the PydanticAI `Agent` around a governed model, dispatch's kernel capability and
the client's toolsets:

- capabilities: the kernel capability first, the client's after it, then the recovery check (02.33b), the
  pair-integrity validator (02.98), the request tail (layers 7-8, 02.97), the tool exposure (layer 5, 02.96),
  and the model guard last. The SDK sorts them by `get_ordering()` (G12): the kernel claims the outermost
  place and to wrap every other capability, the recovery check, the validator, the tail and the exposure the
  innermost tier, and the model guard the innermost place of all. A client capability asking to be outermost
  sorts after the kernel; one that claims to wrap every capability too is a cycle, refused here. The validator
  comes after every client capability, so no request with a tool call split from its result reaches the
  gateway, whatever a client's processor did (`context/pairs.py`, I13). The exposure comes after every client
  capability, so none can put a tool the run's scope does not allow back into the model's request
  (`context/tools.py`); dispatch still sees and denies a call to such a tool. The tail comes after every
  client capability too, so none sees the client's volatile text, the labels or layer 8, or adds anything
  after them (`context/tail.py`); it only replaces the content of untrusted results in place and adds user
  parts at the end of the request's messages, which neither moves a pair nor reaches the exposure, which
  reads only the tool definitions. The recovery check refuses an output the SDK recovered, after an empty
  response, from a response another run wrote, so the SDK asks again (`context/recovery.py`); its hook runs
  for every capability in turn, so only its presence matters.
- toolsets: each wrapped in the kernel's own dispatch guard (`kernel.guard`), outermost, so no tool
  runs without the call's dispatch token. Compose never fills the SDK's own function toolset.
- the model: the `GovernedModel` gateway built, handed to the model guard as `model=`, so the guard
  refuses any other (G1).
- instructions: a text, or the sequence of texts compose gives (the layers of 02.95): the SDK keeps the
  sequence in order and joins it with one newline into one static block.
- options: `deps_type=RunDeps`, text, QuestionAnswer and WorkRecommendation outputs (data only, and the kernel's
  deferred calls always), `end_strategy='early'` (no tool runs beside a final output),
  `instrument=False` (G2: the SDK's instrumentation would see every message, secrets included), and the run's
  output-retry budget `OUTPUT_RETRIES` (3; the tools keep the SDK's 1). The
  constructor takes no `instrument`; it is the agent's attribute, set before anyone holds the agent.

Refused with `SpecRejected` before the build: what the production check (`construction.py`, 02.93) refuses
in any capability or toolset node the caller hands in (`capability_refusals`, `toolset_refusals`): a `Hooks`
capability anywhere in a capability's tree (G13), a dynamic capability or toolset (a function of the run
context: another one each run, out of this check's sight), an `ExternalToolset` (G4), a node hook only the
kernel may implement, and the rest. After the build, the agent is checked once more (`check_engine`): the
production check (`check_composition`: the kernel capability first, the model guard last, every toolset in the
kernel's guard, instrumentation off, the model guard's model, ...), then, by identity, the recovery check among
the capabilities, the pair-integrity validator right before the request tail, the tail right before the tool
exposure, the exposure right before the model guard and the guard's model the governed one compose built; a
failure is refused too (`SpecRejected`: a spec refused at build). `Composer.check` runs the same check again
when runtime starts a run (G12; 02.32), so assemble and run start refuse the same compositions; there a refusal
is `GovernanceBypass`, a request that skips the governed path.

`volatile` is the client's volatile state (layer 7, 02.97): the request tail's port (`VolatileState`,
`context/volatile.py`), called before every request with the run's identity and the request's messages (02.02 part
b); `Composer` passes the client's `@volatile` function (`compose/tools.py:collect_volatile`) or its own.
`untrusted` names the tools whose results the tail labels (layer 7, 02.99), and `status` is its layer-8
port (`RequestStatus`, 02.99): `Composer` passes `context.tail.budget_status`; None adds no layer 8. `pinned` is the
tail's pinned-documents port (`PinnedDocuments`): a built agent's pinned documents as the last, static instruction part of each
request (`context/tail.py`, step 5); None adds nothing.

`UsageLimits` is not the constructor's: runtime (02.32) passes its `_USAGE_LIMITS` at `iter()`, every limit
None (the run's limits are the kernel's, 02.65 review O1) and `count_tokens_before_request=False`.
`GovernedModel.count_tokens` refuses anyway, since a count is a provider request outside the budget.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from pydantic_ai import Agent, ToolOutput
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UserError
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.toolsets import AbstractToolset

from agentogami.contracts import OutputSpec, RunDeps, SpecRejected, ToolSpec
from agentogami.kernel.compose.construction import capability_refusals, check_composition, toolset_refusals
from agentogami.kernel.compose.questions import QuestionAnswer
from agentogami.kernel.context.compaction import Compaction
from agentogami.kernel.context.pairs import PairIntegrity
from agentogami.kernel.context.identity import IdentityCheck
from agentogami.kernel.context.recovery import RecoveryInRun
from agentogami.kernel.context.tail import Asker, MemoryIndex, PinnedDocuments, RecordInView, ReplyLanguage, RequestStatus, RequestTail, Today
from agentogami.kernel.context.tools import ToolExposure
from agentogami.kernel.context.typed_answer import TypedAnswerCheck
from agentogami.kernel.context.work import WorkRecommendation
from agentogami.kernel.context.volatile import SectionedState
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.gateway import GovernedModel, ModelGuard

__all__ = ["OUTPUT_RETRIES", "OUTPUT_TOOL_NAMES", "build_engine", "check_engine"]

# The run's output-retry budget (docs/REFERENCE-PARAMETERS.md, "Output retries of a run"; owner bug 2026-11-04): how often the
# SDK may ask the model again for an answer it can use (an empty or thinking-only response, an output tool's arguments that
# fail validation, a recovered text the kernel refuses). pydantic_ai 1.107.1 counts it over the WHOLE run, never reset after
# progress (`_agent_graph.py:GraphAgentState.consume_output_retry`), and its default is 1, which compose had left: a quality
# case's run that answered empty once after each of two tool rounds failed `UnexpectedModelBehavior`. OBSERVED (Hermes, empty
# answers); applied by us to the SDK's whole output budget: Hermes gives each streak of empty answers 3 retries
# (hermes-agent@0a374d167 agent/empty_response_guard.py `DEFAULT_EMPTY_RETRY_BUDGET`); here the 3 cover the whole run, which
# is stricter, and also bound each output tool's own retries (the SDK sets `_output_toolset.max_retries` from it,
# agent/__init__.py L517-518). The retries are the SDK's own re-asks of the model, each a governed
# request the gateway admits and the run's limits count (design section 7.2); no tool call or write is repeated by them (I7).
# The tool budget stays the SDK's default (1 consecutive failure per tool, reset by a success).
OUTPUT_RETRIES = 3
# The output tools every kernel agent is built with (below): compose's names, never the model's. The worker's failure line
# names only these tools (hosts/worker.py `_said`); any other tool name may be the model's own choice.
_ANSWER_TOOL, _WORK_TOOL = "final_result", "recommend_work"
OUTPUT_TOOL_NAMES = frozenset({_ANSWER_TOOL, _WORK_TOOL})


def build_engine(
    *,
    name: str,
    model: GovernedModel,
    kernel: KernelToolCapability,
    instructions: str | Sequence[str],
    toolsets: Sequence[AbstractToolset[Any]] = (),
    capabilities: Sequence[AbstractCapability[Any]] = (),
    volatile: SectionedState | None = None,
    untrusted: Iterable[str] = (),
    status: RequestStatus | None = None,
    reply_language: ReplyLanguage | None = None,
    today: Today | None = None,
    context_processor: Compaction | None = None,
    work_tools: Sequence[tuple[ToolSpec, str]] = (),
    text_only_sessions: Sequence[str] = (),
    questions_off: bool = False,
    pinned: PinnedDocuments | None = None,
    record_in_view: RecordInView | None = None,
    memory: MemoryIndex | None = None,
    asker: Asker | None = None,
    unlisted: frozenset[str] = frozenset(),
    reply_tools: frozenset[str] = frozenset(),
    output: OutputSpec | None = None,
    trim_on_return: bool = False,
) -> Agent[RunDeps, str | QuestionAnswer | WorkRecommendation | DeferredToolRequests]:
    """The kernel agent `name` (see the module docstring). Raises `SpecRejected` for a refused
    capability or toolset, an order the SDK cannot resolve, or a built agent that fails its check. With `output` (a typed
    answer, `AgentSpec.output`), the typed-answer check follows the identity check (`context/typed_answer.py`). `trim_on_return`
    is the spec's (`AgentSpec.trim_on_return`)."""
    refusals = [*capability_refusals(capabilities), *toolset_refusals(toolsets)]
    if context_processor is not None and type(context_processor) is not Compaction:
        refusals.append("context: only the owned Compaction processor may occupy the context slot")
    if not isinstance(model, GovernedModel):
        refusals.append(f"model: {type(model).__name__} is not a GovernedModel (G1)")
    if refusals:
        raise SpecRejected({"refusals": refusals})

    # Pattern from deepagents@4394bcd libs/deepagents/deepagents/graph.py:create_deep_agent (L864-961:
    # the scaffolding middleware first, the caller's after it, checked against `_REQUIRED_MIDDLEWARE`
    # (L242-257), then one `create_agent` call), with changes: the scaffolding is the kernel capability
    # and the model guard, the SDK places them by their ordering, and a conflict is refused, never
    # resolved by dropping the caller's capability.
    guard = ModelGuard(kernel.ledger, model=model)  # the kernel's own ledger, so the guard sees its refusals
    # after every client capability, before the guard; no question card for a public channel's sessions; none
    # in any session of a customer agent (`questions_off`)
    exposure = ToolExposure(work_tools, text_only_sessions=text_only_sessions, card_tool=_ANSWER_TOOL,
                            questions_off=questions_off, unlisted=unlisted,
                            held=kernel.held)   # Dispatch and the request read one hold
    kernel.exposure = exposure   # An unknown tool name is answered with what this request offers
    # after every client capability, before the exposure: the same
    # H3-06: layer 7 reads the stored history for every agent, never the copy shortening or compaction changed
    #, so research the brain opened stays in its records after its result is shortened.
    tail = RequestTail(volatile, untrusted=frozenset(untrusted), status=status,
                       canonical_history=True, reply_language=reply_language, today=today, pinned=pinned, record_in_view=record_in_view, memory=memory,
                       asker=asker,
                       projections=context_processor, trim_on_return=trim_on_return)
    pairs = PairIntegrity()  # after every client capability, before the tail: the same
    recovery = RecoveryInRun()  # in the innermost tier; its output hook needs no place (context/recovery.py)
    # Right after the recovery check, the same tier and the same reason (context/identity.py); it also refuses a
    # reply marker that cannot be placed, for an agent with `reply_tools`
    identity = IdentityCheck(reply_tools=reply_tools)
    # A typed answer is checked right after, in the same tier, within the same output retries (context/typed_answer.py)
    typed = [] if output is None else [TypedAnswerCheck(output)]
    try:
        agent: Agent[RunDeps, str | QuestionAnswer | WorkRecommendation | DeferredToolRequests] = Agent(
            model,
            name=name,
            instructions=instructions,
            deps_type=RunDeps,
            output_type=[str, ToolOutput(QuestionAnswer, name=_ANSWER_TOOL),
                         ToolOutput(WorkRecommendation, name=_WORK_TOOL), DeferredToolRequests],
            toolsets=[kernel.guard(toolset) for toolset in toolsets],
            capabilities=[kernel, *capabilities, recovery, identity, *typed,
                          *([] if context_processor is None else [context_processor]), pairs, tail, exposure, guard],
            end_strategy="early",
            retries={"output": OUTPUT_RETRIES},
        )
    except UserError as error:
        names = ", ".join(type(cap).__name__ for cap in capabilities) or "none"
        raise SpecRejected(
            {"refusals": [f"capabilities: their order cannot keep the kernel capability first ({names}): {error}"]}
        ) from None
    agent.instrument = False
    if refusals := check_engine(agent, kernel, recovery, pairs, tail, exposure, guard, model,
                               context_processor=context_processor):
        raise SpecRejected({"refusals": refusals})
    return agent


def check_engine(
    agent: Agent[Any, Any],
    kernel: KernelToolCapability,
    recovery: RecoveryInRun,
    pairs: PairIntegrity,
    tail: RequestTail,
    exposure: ToolExposure,
    guard: ModelGuard,
    model: GovernedModel,
    *,
    context_processor: Compaction | None = None,
) -> list[str]:
    """Every refusal of `agent`, in words: what the production check refuses (`check_composition` with `kernel`
    and `guard`: the kernel capability first, the model guard last, ...), `recovery` not among the agent's
    capabilities, `pairs` not right before `tail`, `tail` not right before `exposure` and `exposure` not right
    before `guard` by identity, and `guard` not holding `model`, the governed model compose built. `[]` is an agent
    that may run. `build_engine` runs it on the agent it built and raises `SpecRejected` with the list;
    `Composer.check` runs it again at run start (G12) with the instances it built the agent with and raises
    `GovernanceBypass`.

    The validator's rule reads its place next to the tail, not its index from the end, so a capability between
    the tail and the exposure is the tail rule's refusal alone; together the four rules leave only the tail, the
    exposure and the guard after the validator. The recovery check's place is free: its `before_output_process`
    runs for every capability in turn, none wrapping another."""
    refusals = check_composition(agent, kernel, guard)
    top = list(agent.root_capability.capabilities)
    if len(top) < 2 or top[-2] is not exposure:
        refusals.append("capabilities: the tool exposure is not right before the model guard (design section 10.1 L991)")
    if len(top) < 3 or top[-3] is not tail:
        refusals.append(
            "capabilities: the request tail is not right before the tool exposure (design section 10.1 L990-993)"
        )
    at = next((index for index, cap in enumerate(top) if cap is pairs), None)
    if context_processor is not None and (at is None or at == 0 or top[at - 1] is not context_processor):
        refusals.append("capabilities: the owned context processor is not right before the pair-integrity validator")
    if any(isinstance(cap, Compaction) and cap is not context_processor for cap in top):
        refusals.append("capabilities: an unbound owned context processor occupies a client capability slot")
    if at is None or at + 1 >= len(top) or top[at + 1] is not tail:
        refusals.append(
            "capabilities: the pair-integrity validator is not right before the request tail (design section 10.1 "
            "L1001, I13)"
        )
    if not any(cap is recovery for cap in top):
        refusals.append("capabilities: the recovery check is missing (design section 7.1 L565-567)")
    # The identity check holds no state, so its kind is checked, not the instance; run start holds it too (G12).
    if not any(type(cap) is IdentityCheck for cap in top):
        refusals.append("capabilities: the identity check is missing (design section 10.1 L984)")
    if guard.model is not model:
        refusals.append("model: the model guard's model is not the GovernedModel compose built (G1)")
    return refusals
