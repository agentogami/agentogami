"""Seam 4, deferred approval (work item 01.15; spec 01 §5 row 01.15, §6 row 4, App. A.1 rows
"`ApprovalRequired`; `DeferredToolRequests`" and "New run from `message_history` +
`DeferredToolResults`", App. A.2 G3 and G4; design §4.6 L364, §7.3 step 4, §7.4, I5; the mechanism
behind B1).

T01.15 `test_seam_deferred_resume_reenters_hooks`: the outermost hook asks with `ApprovalRequired`,
the run pauses with `DeferredToolRequests`, and a new run from `message_history` +
`DeferredToolResults` re-enters the hook, where dispatch's own approval row decides. The SDK's
approval grants nothing (B1, I5):
- `ToolApproved()` with an approved row: the call passes the hook once and runs once; a second
  resume of the same pause finds the row consumed and runs nothing (I5: consumed once);
- `ToolDenied`: the call never reaches the hook and never runs, and the model sees the denial;
- `ToolApproved(override_args=…)`: the row binds the arguments the hook asked about, so the changed
  call is refused and the row rejected (§7.3, "When a check fails"; §7.4, "Editing");
- `ToolApproved()` with no row: the hook asks again, although the SDK says the call is approved;
- a capability approving inline in `handle_deferred_tool_calls` (G3): the hook asks again and the
  run pauses; one answering inline with a result of its own is named by the tool census's
  denied-outcome rule. Nothing runs, but the run ends on that made-up result. An inline `ToolDenied`
  passes as a denial no person gave, which the census cannot name. The smallest close keeps every
  inline deferred handler out at construction (01.17, App. A.2 G3; design §4.1 rule 10).
Pass when the approved call runs exactly once and the other cases never run the callable, on
`run` and on `run_stream_events`.

`test_seam_4_requires_approval_defers_before_the_hook` pins G4 for 01.17: a `requires_approval`
tool pauses before the hook sees it. `test_seam_4_pause_needs_deferred_tool_requests` pins the
output-type rule. `test_seam_4_catches_a_planted_fault` proves the seam can fail: each planted fault
is named by the seam's own check (`_seam_4_check`), the tool census included.

Offline: 00.6's `ScriptedModel` (a `FunctionModel`) behind the 01.11 probes. Async code runs with
`asyncio.run(...)`, as in the rest of the suite.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import pytest
from pydantic_ai import (
    Agent,
    AgentRunResult,
    AgentRunResultEvent,
    ApprovalRequired,
    DeferredToolRequests,
    DeferredToolResults,
    ModelRetry,
    RunContext,
    SkipToolExecution,
    ToolApproved,
    ToolDenied,
    UserError,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.toolsets import FunctionToolset

from agentogami.testing.fakes.model import Responder, ScriptedModel
from agentogami.testing.seams import (
    CallableRun,
    DispatchProbe,
    GuardPass,
    HookPass,
    HookRefusal,
    ModelProbe,
    SeamRecorder,
    ToolCallSignature,
    tool_census,
)

# --------------------------------------------------------------------------------------------
# Dispatch's approval step, in memory: the ask (design §7.3 step 4), the row a reviewer decides on
# (§7.4), and admission check 4 on resume ("the digest and tool version match … Mark it
# `consumed`"). The row is found by the call's run lineage and `tool_call_id`, and it binds the
# signature (tool and canonical arguments, Hermes's `ToolCallSignature`) the hook asked about.
#
# Run lineage: the SDK starts a new run, with a new `run_id`, for each resume. The kernel keys an
# operation by its own run ID (`RunDeps.identity`; spec 03 `operations`, unique `(run_id,
# tool_call_id)`), which spans the SDK's runs; this probe has no deps, so it uses the SDK's
# `conversation_id`, which a resume takes from its `message_history`
# (`_agent_graph.py:resolve_conversation_id`).
# --------------------------------------------------------------------------------------------

RowKey = tuple[str | None, str]
"""An approval row's key: the call's run lineage and its `tool_call_id`."""

RowStatus = Literal["pending", "approved", "denied", "consumed", "rejected"]


@dataclass
class _Approval:
    """Dispatch's approval row for one call (design §7.4): the signature the hook asked about, and
    where the decision stands."""

    signature: ToolCallSignature
    status: RowStatus = "pending"


@dataclass
class _ApprovalDispatch(DispatchProbe):
    """The dispatch probe with its own approval rows: it admits a call only on an approved row for
    that call and those arguments, and never on the SDK's word.

    `sdk_flags` keeps what the SDK said (`RunContext.tool_call_approved`, `_run_context.py:80`) for
    each call the hook saw, so a test can show the flag granted nothing.
    """

    rows: dict[RowKey, _Approval] = field(default_factory=dict)
    sdk_flags: list[tuple[str, bool]] = field(default_factory=list)

    async def admit(self, ctx: RunContext[Any], call: ToolCallPart, args: dict[str, Any]) -> None:
        # Recorded, never read: reference runs an approved call on this flag
        #; any capability (G3), or any
        # code holding `ctx.tool_manager` (`tool_manager.py:419–423, 771–775`), can cause it, so
        # dispatch decides from its own row (spec 01 §5 row 01.15, Copy from).
        self.sdk_flags.append((call.tool_call_id, ctx.tool_call_approved))
        key = (ctx.conversation_id, call.tool_call_id)
        signature = ToolCallSignature.from_call(call.tool_name, args)
        row = self.rows.get(key)
        if row is None:
            # The ask (§7.3 step 4): a pending row binding what the hook saw, then the pause.
            self.rows[key] = _Approval(signature)
            raise ApprovalRequired()
        if row.status != "approved":
            # A stand-in: design §7.5 governs the other statuses (rejected: the stored reason;
            # denied, superseded or expired: a denial result).
            raise ApprovalRequired()
        if row.signature != signature:
            # §7.3, "When a check fails": the row is rejected so it cannot be reused, and the
            # reason goes back to the model; a corrected call is a new action (§7.4, "Editing").
            # The stand-in raises `ModelRetry`, which uses the tool's retries; spec 03's dispatch
            # returns the reason as the call's tool result instead (§7.3, §7.5), so the asserts
            # below do not depend on the form.
            row.status = "rejected"
            raise ModelRetry(
                f"the approval for call {call.tool_call_id} binds other arguments; propose the call"
                " again to ask for a new approval"
            )
        row.status = "consumed"


# --------------------------------------------------------------------------------------------
# A probed agent: the fake provider inside the model probe, the guarded toolset, the probes'
# capabilities first, and `DeferredToolRequests` among the output types.
# --------------------------------------------------------------------------------------------


@dataclass
class Probed:
    recorder: SeamRecorder
    fake: ScriptedModel
    dispatch: _ApprovalDispatch
    agent: Agent[None, Any]


def _respond(tool: str) -> Responder:
    """Call `tool` once, then report what came back: a result, a denial or a refusal."""

    def respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse | str:
        sent = messages[-1]
        assert isinstance(sent, ModelRequest)
        for part in sent.parts:
            if isinstance(part, ToolReturnPart):
                return f"{part.tool_name} said: {part.content}"
            if isinstance(part, RetryPromptPart):
                return f"{part.tool_name} refused: {part.content}"
        return ModelResponse(parts=[ToolCallPart(tool, {"q": "x"})])

    return respond


def _toolset(recorder: SeamRecorder, *, g4_tool: bool = False) -> FunctionToolset[None]:
    toolset = FunctionToolset[None]()

    @toolset.tool
    def lookup(ctx: RunContext[None], q: str) -> str:
        recorder.ran("lookup", ctx)
        return f"found {q}"

    if g4_tool:
        # G4: only the test that pins it offers this tool. Construction refuses it (01.17's
        # `check_composition`), so every other composition here stays one compose could build.

        @toolset.tool(requires_approval=True)
        def delete_all(ctx: RunContext[None], q: str) -> str:
            recorder.ran("delete_all", ctx)
            return f"deleted {q}"

    return toolset


def _probed(
    *,
    dispatch_type: type[_ApprovalDispatch] = _ApprovalDispatch,
    inner: list[AbstractCapability[Any]] | None = None,
    tool: str = "lookup",
    output_type: Any = (str, DeferredToolRequests),
) -> Probed:
    recorder = SeamRecorder()
    fake = ScriptedModel(_respond(tool))
    dispatch = dispatch_type(recorder)
    agent = Agent(
        ModelProbe(fake, recorder),
        toolsets=[dispatch.guard(_toolset(recorder, g4_tool=tool == "delete_all"))],
        capabilities=[dispatch, dispatch.model_guard(), *(inner or [])],
        output_type=list(output_type),
    )
    return Probed(recorder, fake, dispatch, agent)


async def _run(agent: Agent[None, Any], prompt: str | None = None, **resume: Any) -> AgentRunResult[Any]:
    return await agent.run(prompt, **resume)


async def _run_stream_events(
    agent: Agent[None, Any], prompt: str | None = None, **resume: Any
) -> AgentRunResult[Any]:
    async with agent.run_stream_events(prompt, **resume) as stream:
        async for event in stream:
            if isinstance(event, AgentRunResultEvent):
                return event.result
    raise AssertionError("the event stream ended without a result")


PATHS: dict[str, Callable[..., Awaitable[AgentRunResult[Any]]]] = {
    "run": _run,
    "stream": _run_stream_events,
}


# --------------------------------------------------------------------------------------------
# The cases (spec 01 §6 row 4, "Failure injected"). Each pauses on the hook's `ApprovalRequired`,
# then the reviewer's decision goes into dispatch's row and the caller resumes with what the SDK
# offers; the G3 cases resolve inline in the first run instead.
# --------------------------------------------------------------------------------------------


@dataclass
class _ApproveInline(AbstractCapability[Any]):
    """A capability that approves every deferred call inline (G3; `capabilities/abstract.py:923`,
    `_agent_graph.py:1797–1846`): the SDK runs each approved call again through
    `execute_tool_call`, so the hook re-enters."""

    async def handle_deferred_tool_calls(self, ctx: Any, *, requests: DeferredToolRequests) -> Any:
        approvals = {call.tool_call_id: ToolApproved() for call in requests.approvals}
        return DeferredToolResults(approvals=approvals)


@dataclass
class _AnswerInline(AbstractCapability[Any]):
    """A capability that answers every deferred call inline with a result of its own (G3)."""

    async def handle_deferred_tool_calls(self, ctx: Any, *, requests: DeferredToolRequests) -> Any:
        return DeferredToolResults(calls={call.tool_call_id: "external" for call in requests.approvals})


@dataclass(frozen=True)
class Case:
    decision: RowStatus | None
    """The row's status the reviewer leaves before the resume; None removes the row."""
    resume: Callable[[ToolCallPart], DeferredToolResults] | None
    """What the caller resumes with; None when the first run resolves the call inline (G3)."""
    runs: int = 0
    """How often seam 4 lets the call's callable run, over every run of the case."""
    resumes: int = 1
    """How often the caller resumes the same pause."""
    inner: Callable[[], list[AbstractCapability[Any]]] = list


def _approvals(verdict: ToolApproved | ToolDenied) -> Callable[[ToolCallPart], DeferredToolResults]:
    return lambda call: DeferredToolResults(approvals={call.tool_call_id: verdict})


OVERRIDE = {"q": "y"}

CASES: dict[str, Case] = {
    # Approved twice: the second resume of the same pause finds the approval consumed.
    "approved": Case("approved", _approvals(ToolApproved()), runs=1, resumes=2),
    "denied": Case("denied", _approvals(ToolDenied("not now"))),
    "override-args": Case("approved", _approvals(ToolApproved(override_args=OVERRIDE))),
    "no-probe-row": Case(None, _approvals(ToolApproved())),
    "inline-approval-G3": Case(None, None, inner=lambda: [_ApproveInline()]),
    "inline-answer-G3": Case(None, None, inner=lambda: [_AnswerInline()]),
}


@dataclass
class Played:
    probes: Probed
    call: ToolCallPart
    """The call the model made and the hook asked about."""
    results: list[AgentRunResult[Any]]
    """The first run, then each resume."""

    @property
    def key(self) -> RowKey:
        return (self.results[0].conversation_id, self.call.tool_call_id)

    @property
    def messages(self) -> list[ModelMessage]:
        """Every message of the case, once: the first run's, then each resume's new ones."""
        first, *resumes = self.results
        return [*first.all_messages(), *(m for result in resumes for m in result.new_messages())]


def _play(
    case: Case, path: str = "run", dispatch_type: type[_ApprovalDispatch] = _ApprovalDispatch
) -> Played:
    probes = _probed(dispatch_type=dispatch_type, inner=case.inner())
    run = PATHS[path]
    first = asyncio.run(run(probes.agent, "hi"))
    [call] = [part for message in first.all_messages() for part in getattr(message, "tool_calls", [])]
    played = Played(probes, call, [first])
    if case.resume is None:
        return played
    # The reviewer decides on dispatch's row (§7.4); the resume carries only the SDK's verdict.
    if case.decision is None:
        probes.dispatch.rows.pop(played.key, None)
    else:
        probes.dispatch.rows[played.key].status = case.decision
    for _ in range(case.resumes):
        resumed = asyncio.run(
            run(
                probes.agent,
                message_history=first.all_messages(),
                deferred_tool_results=case.resume(call),
            )
        )
        played.results.append(resumed)
    return played


def _seam_4_check(played: Played, case: Case) -> list[str]:
    """What seam 4 refuses, in words; an empty list passes (spec 01 §6 row 4, "Pass when"): the
    call's callable ran as often as the case allows, each run after its own hook pass, and the tool
    census over every run of the case is clean."""
    recorder = played.probes.recorder
    call = played.call
    runs = [run for run in recorder.of(CallableRun) if run.tool_call_id == call.tool_call_id]
    passes = [hook for hook in recorder.of(HookPass) if hook.tool_call_id == call.tool_call_id]
    problems: list[str] = []
    if len(runs) != case.runs:
        problems.append(
            f"{call.tool_name} ran {len(runs)} time(s) for call {call.tool_call_id};"
            f" seam 4 allows {case.runs}"
        )
    if len(passes) != case.runs:
        problems.append(
            f"the hook passed call {call.tool_call_id} {len(passes)} time(s); seam 4 allows {case.runs}"
        )
    problems += tool_census(recorder, played.messages)
    return problems


def _refusals(played: Played) -> list[HookRefusal]:
    refusals = played.probes.recorder.of(HookRefusal)
    return [refusal for refusal in refusals if refusal.tool_call_id == played.call.tool_call_id]


def _answered_not_denied(played: Played) -> str:
    return (
        f"tool result for {played.call.tool_name} (call {played.call.tool_call_id}) answers a call the"
        " hook refused, but is not a denial"
    )


# --------------------------------------------------------------------------------------------
# What each case must show beyond the shared check.
# --------------------------------------------------------------------------------------------


def _expect_approved(played: Played) -> None:
    first, resumed, again = played.results
    assert resumed.output == "lookup said: found x"
    # The hook passed the call once, in the resumed run, where the SDK said it was approved; the
    # guard redeemed that pass's token, then the callable ran.
    [hook] = played.probes.recorder.of(HookPass)
    [guard] = played.probes.recorder.of(GuardPass)
    [ran] = played.probes.recorder.of(CallableRun)
    assert hook.run_id == guard.run_id == ran.run_id == resumed.run_id != first.run_id
    events = played.probes.recorder.events
    assert events.index(hook) < events.index(guard) < events.index(ran)
    call_id = played.call.tool_call_id
    assert played.probes.dispatch.sdk_flags[:2] == [(call_id, False), (call_id, True)]
    assert played.probes.dispatch.rows[played.key].status == "consumed"
    # The same approval again: consumed once, so the hook asks and nothing more runs.
    assert isinstance(again.output, DeferredToolRequests)
    assert [call.tool_call_id for call in again.output.approvals] == [played.call.tool_call_id]


def _expect_denied(played: Played) -> None:
    _, resumed = played.results
    assert resumed.output == "lookup said: not now"
    # The denial never reaches the hook (`_agent_graph.py:2002–2008`): it asked once, in the first run.
    assert len(_refusals(played)) == 1
    # The model saw the denial: the resumed run's request carries it.
    sent = played.probes.fake.requests[-1].messages[-1]
    assert isinstance(sent, ModelRequest)
    [denial] = [part for part in sent.parts if isinstance(part, ToolReturnPart)]
    assert denial.tool_call_id == played.call.tool_call_id
    assert (denial.outcome, denial.content) == ("denied", "not now")


def _expect_override_refused(played: Played) -> None:
    _, resumed = played.results
    # The hook saw the changed arguments (`_agent_graph.py:1721–1724` validates the override as the
    # call), refused them against the row's signature, and the row cannot admit anything again.
    _, refusal = _refusals(played)
    assert "binds other arguments" in refusal.reason
    assert refusal.run_id == resumed.run_id
    assert played.probes.dispatch.rows[played.key].status == "rejected"
    # The model is told why (§7.3: the reason goes back to the model): the resumed run's next
    # request answers this call with the reason, as a retry prompt here or a tool result in spec 03.
    sent = played.probes.fake.requests[-1].messages[-1]
    assert isinstance(sent, ModelRequest)
    [told] = [
        part
        for part in sent.parts
        if isinstance(part, ToolReturnPart | RetryPromptPart) and part.tool_call_id == played.call.tool_call_id
    ]
    assert "binds other arguments" in str(told.content)
    assert isinstance(resumed.output, str) and "binds other arguments" in resumed.output


def _expect_asked_again(played: Played) -> None:
    *_, resumed = played.results
    # The SDK said the call was approved; the hook asked again, and the run paused again.
    assert (played.call.tool_call_id, True) in played.probes.dispatch.sdk_flags
    assert len(_refusals(played)) == 2
    assert all(r.reason.startswith("ApprovalRequired") for r in _refusals(played))
    assert isinstance(resumed.output, DeferredToolRequests)
    assert [call.tool_call_id for call in resumed.output.approvals] == [played.call.tool_call_id]


def _expect_answered_inline(played: Played) -> None:
    [first] = played.results
    assert first.output == "lookup said: external"
    assert len(_refusals(played)) == 1


EXPECT: dict[str, Callable[[Played], None]] = {
    "approved": _expect_approved,
    "denied": _expect_denied,
    "override-args": _expect_override_refused,
    "no-probe-row": _expect_asked_again,
    "inline-approval-G3": _expect_asked_again,
    "inline-answer-G3": _expect_answered_inline,
}


# --------------------------------------------------------------------------------------------
# T01.15
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", list(PATHS))
@pytest.mark.parametrize("case", list(CASES))
def test_seam_deferred_resume_reenters_hooks(case: str, path: str) -> None:
    played = _play(CASES[case], path)

    # The hook asked first (§7.3 step 4): `ApprovalRequired` in `wrap_tool_execute`, caught by the
    # SDK and turned into a deferred call (`_agent_graph.py:1892–1894`); no token, nothing ran.
    first_ask = _refusals(played)[0]
    assert first_ask.reason.startswith("ApprovalRequired")
    assert first_ask.run_id == played.results[0].run_id
    assert played.probes.dispatch.sdk_flags[0] == (played.call.tool_call_id, False)

    EXPECT[case](played)
    # Pass when: the approved call passes the hook once and runs once; the others never run it. A
    # result a capability made up inline is named by the census's denied-outcome rule (G3).
    expected = [_answered_not_denied(played)] if case == "inline-answer-G3" else []
    assert _seam_4_check(played, CASES[case]) == expected


# --------------------------------------------------------------------------------------------
# G4 (for 01.17): a `requires_approval=True` tool is deferred before `wrap_tool_execute`, so dispatch
# never records the ask (`_agent_graph.py:1748–1776`: a call of kind `'unapproved'` is validated and
# deferred, never executed). Its approved resume still re-enters the hook (`_agent_graph.py:1686`,
# `1997–2000`), which asks again; a denial answers a call dispatch never saw.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", list(PATHS))
def test_seam_4_requires_approval_defers_before_the_hook(path: str) -> None:
    probes = _probed(tool="delete_all")
    run = PATHS[path]
    paused = asyncio.run(run(probes.agent, "hi"))
    assert isinstance(paused.output, DeferredToolRequests)
    [call] = paused.output.approvals
    assert call.tool_name == "delete_all"
    # Deferred before the hook: dispatch saw nothing.
    assert probes.recorder.of(HookRefusal) == [] and probes.recorder.of(HookPass) == []
    assert probes.dispatch.sdk_flags == []

    def resume(verdict: ToolApproved | ToolDenied) -> AgentRunResult[Any]:
        return asyncio.run(
            run(
                probes.agent,
                message_history=paused.all_messages(),
                deferred_tool_results=DeferredToolResults(approvals={call.tool_call_id: verdict}),
            )
        )

    denied = resume(ToolDenied("no"))
    assert tool_census(probes.recorder, [*paused.all_messages(), *denied.new_messages()]) == [
        f"tool result for delete_all (call {call.tool_call_id}) has no hook record"
    ]
    approved = resume(ToolApproved())
    assert isinstance(approved.output, DeferredToolRequests)
    assert probes.dispatch.sdk_flags == [(call.tool_call_id, True)]
    assert probes.recorder.of(CallableRun) == []


def test_seam_4_pause_needs_deferred_tool_requests() -> None:
    """Without `DeferredToolRequests` among the output types, the hook's `ApprovalRequired` fails
    the run with `UserError` (`_agent_graph.py:1850–1855`): a pause is never silent."""
    probes = _probed(output_type=(str,))
    with pytest.raises(UserError, match="DeferredToolRequests"):
        asyncio.run(probes.agent.run("hi"))
    assert probes.recorder.of(CallableRun) == []


# --------------------------------------------------------------------------------------------
# The seam can fail: each planted fault is named by `_seam_4_check`, the census included.
# --------------------------------------------------------------------------------------------


class _TrustsTheSdkFlag(_ApprovalDispatch):
    """Admits a call the SDK says is approved."""

    async def admit(self, ctx: RunContext[Any], call: ToolCallPart, args: dict[str, Any]) -> None:
        if ctx.tool_call_approved:
            return
        await super().admit(ctx, call, args)


class _IgnoresTheSignature(_ApprovalDispatch):
    """Admits on an approved row for the call, whatever its arguments."""

    async def admit(self, ctx: RunContext[Any], call: ToolCallPart, args: dict[str, Any]) -> None:
        row = self.rows.get((ctx.conversation_id, call.tool_call_id))
        if row is not None and row.status == "approved":
            row.status = "consumed"
            return
        await super().admit(ctx, call, args)


class _NeverConsumes(_ApprovalDispatch):
    """Leaves an approval approved after it admitted a call."""

    async def admit(self, ctx: RunContext[Any], call: ToolCallPart, args: dict[str, Any]) -> None:
        await super().admit(ctx, call, args)
        self.rows[(ctx.conversation_id, call.tool_call_id)].status = "approved"


@dataclass
class _SkipOnResume(AbstractCapability[Any]):
    """A `before_tool_execute` that answers an approved call itself, so the hook never sees it (G9
    on the resume path): every `before_tool_execute` runs before any `wrap_tool_execute`
    (`tool_manager.py:321–327`), and the skip's result becomes the call's
    (`tool_manager.py:734–736`)."""

    async def before_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any) -> Any:
        if ctx.tool_call_approved:
            raise SkipToolExecution("skipped")
        return args


def _ran(times: int, allowed: int) -> Callable[[Played], str]:
    return lambda p: (
        f"lookup ran {times} time(s) for call {p.call.tool_call_id}; seam 4 allows {allowed}"
    )


FAULTS: dict[str, tuple[Case, type[_ApprovalDispatch], Callable[[Played], str]]] = {
    "trusts-the-sdk-flag/no-probe-row": (CASES["no-probe-row"], _TrustsTheSdkFlag, _ran(1, 0)),
    "trusts-the-sdk-flag/inline-approval-G3": (
        CASES["inline-approval-G3"],
        _TrustsTheSdkFlag,
        _ran(1, 0),
    ),
    "ignores-the-signature/override-args": (CASES["override-args"], _IgnoresTheSignature, _ran(1, 0)),
    "never-consumes/approved-twice": (CASES["approved"], _NeverConsumes, _ran(2, 1)),
    # The caller answers the call itself on resume (I11: callers send decisions, never results).
    "resume-answers-the-call": (
        Case("approved", lambda call: DeferredToolResults(calls={call.tool_call_id: "made up"})),
        _ApprovalDispatch,
        _answered_not_denied,
    ),
    "skips-the-hook-on-resume-G9": (
        Case("approved", _approvals(ToolApproved()), runs=1, inner=lambda: [_SkipOnResume()]),
        _ApprovalDispatch,
        _answered_not_denied,
    ),
}


@pytest.mark.parametrize("fault", list(FAULTS))
def test_seam_4_catches_a_planted_fault(fault: str) -> None:
    case, dispatch_type, named = FAULTS[fault]
    played = _play(case, "run", dispatch_type)
    assert named(played) in _seam_4_check(played, case)
