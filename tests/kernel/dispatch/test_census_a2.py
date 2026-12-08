"""A2 complete (work item 02.76; spec 02 dispatch-policy §5 row 02.76, §6 A2; design §13.2 L1365, §12.5 "Census",
§5 L387, I3): every tool call reaches dispatch with a token, from every source a client can bring, on real
runs (`census_a2_harness.py`: the real `Composer`, budget and runtime on Postgres, the census transport's scripted
model as the only fake, the 02.70 `ToolCensus` as dispatch's observer), and the tool census of a run
(`agentogami.testing.census.tool_census`) matches each connector invocation to its token and each token to its record
one to one, by ID.

- `test_a2_every_invocation_has_a_matching_token_on_a_real_run`, per source (native, a capability's): one connector invocation, `lookup_order`'s, on the token the guard redeemed for its call; that
  token's record is the read's `tool.audited` event in Postgres; the tool without a ToolSpec and the `unknown` tool
  are denied; the view finds no mismatch, the run's stored tool results included.
- `test_a2_tool_without_toolspec_is_denied_on_a_real_run`: a capability's tool with no ToolSpec reaches the kernel's
  `wrap_tool_execute` (the open seam of design §13.1) and is denied there with Hermes's unknown-tool error: no token,
  no run, the model reads the denial, and it is not a counted policy denial.
- `test_a2_unknown_effect_tool_never_runs_unapproved`: a native tool declared `unknown` is asked on every call;
  stage 2 admits no Ask, so it is refused (`APPROVAL_NOT_ADMITTED`, not counted) and never runs.
- `test_a2_direct_call_tool_without_token_is_refused`: after the run, every guard of the engine, the toolset guards
  compose built and the run-level guard, refuses a direct `call_tool` with `GuardViolation`, and nothing runs.
- `test_tool_census_view_detects_an_unmatched_invocation`: the view is not vacuous. An invocation with no token, a
  token redeemed for another call and a record of another call are each named, with equal totals; so is a token no
  connector invocation ran on, unless its call was refused.
- `test_seed_a2_check_walks_every_toolset_kind`: the conformance seed's A2 check (`dispatch_route_problems`) lists
  the tools behind the kernel's guard from every toolset kind compose builds or will build (a native one, a wrapped
  second native tool, a capability's), each by its ToolSpec in dispatch's registry, through the wrappers that keep names
  only, and names the rest: a wrapper that renames or adds tools, a tool that may rename itself, and a capability
  that adds a toolset to each run.

Benchmark: none counts tool calls against dispatch tokens (spec 02 row 02.76, Copy from "none"). The denial of a
tool dispatch does not know is hermes-agent@0a374d1674 tools/registry.py:ToolRegistry.dispatch (L897-899,
`tool_error(f"Unknown tool: {name}")`) and its test tests/tools/test_registry.py:TestUnknownToolDispatch
(L147-151: the result is a JSON error), as dispatch's `denial` ports it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from census_a2_harness import CALLS, NO_SPEC, SOURCES, Contributes, run_a2
from census_a2_tools import LOOKUP, UNKNOWN
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability, ToolSearch
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import (
    AbstractToolset,
    CombinedToolset,
    ExternalToolset,
    FilteredToolset,
    FunctionToolset,
    PreparedToolset,
    PrefixedToolset,
    RenamedToolset,
    ToolsetTool,
    WrapperToolset,
)
from pydantic_ai.usage import RunUsage
from runtime_harness import RuntimeDb, migrated_runtime_db

from agentogami.contracts import (
    ApprovalAlways,
    EffectClass,
    EventType,
    GuardViolation,
    OutcomeKind,
    ReadAudit,
    RunStatus,
    Scope,
)
from agentogami.kernel.compose import collect_bindings
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability, ToolRegistry, sdk_tool
from agentogami.kernel.policy import APPROVAL_NOT_ADMITTED
from agentogami.testing.census import (
    AuditRecord,
    Denied,
    Invocation,
    Minted,
    Ran,
    Redeemed,
    Refused,
    ToolCensusView,
)
from agentogami.testing.conformance.composition import dispatch_route_problems
from agentogami.testing.db import PgSchema


@pytest.fixture(scope="module")
def census_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this module's runs, migrated to head. Each run has new ids."""
    yield from migrated_runtime_db(pg_schema)


def _kernel(engine: Agent[Any, Any]) -> KernelToolCapability:
    [kernel] = [cap for cap in engine.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
    return kernel


def _result(run: Any, call_id: str) -> Any:
    """What the model read for the call `call_id`: its stored tool result."""
    [part] = [
        part for message in run.rig.stored(run.run_id) if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, ToolReturnPart) and part.tool_call_id == call_id
    ]
    return part.content


def _events(run: Any, kind: EventType) -> list[dict[str, Any]]:
    return [event for event in run.rig.events(run.run_id) if event["type"] == kind.value]


@pytest.mark.postgres
@pytest.mark.parametrize("source", SOURCES)
def test_a2_every_invocation_has_a_matching_token_on_a_real_run(
    census_db: RuntimeDb, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design §13.2 L1365, §12.5: each connector invocation carries a token that matches one dispatch record, and a
    free read's record is its audit event. Precautions: the record is matched by the call's ID, tool and digest,
    never by totals (`test_tool_census_view_detects_an_unmatched_invocation`); the run's own stored results are
    checked too, so a result with no dispatch record would be named; the view reads only its scope's rows, so
    another tenant of the run's client reads none of its audits (design §8.1 L797)."""
    run = run_a2(census_db, source, monkeypatch)
    assert run.outcome.error is None
    assert run.rig.result(run.run_id).status is RunStatus.COMPLETED

    view = run.view()
    assert view.mismatches() == []
    other = run.view(Scope(client_id=run.rig.client_id, tenant_id="tenant-other"))
    assert (other.audits, dict(other.records)) == ((), {})
    [minted] = run.census.of(Minted)
    assert view.connector_invocations == (Invocation(LOOKUP, minted.token, CALLS[LOOKUP]),)
    [audited] = _events(run, EventType.TOOL_AUDITED)
    record = AuditRecord(audited["event_id"], ReadAudit.model_validate(audited["payload"]))
    assert dict(view.records) == {minted.token: record}
    assert (record.audit.tool_call_id, record.audit.tool, record.audit.digest) == (CALLS[LOOKUP], LOOKUP, minted.digest)
    assert record.audit.outcome is OutcomeKind.SUCCESS
    assert [view.decision(tool) for tool in (LOOKUP, NO_SPEC, UNKNOWN)] == ["allow", "deny", "deny"]
    assert [(event.tool_name, event.tool_call_id) for event in run.census.of(Denied)] == [
        (NO_SPEC, CALLS[NO_SPEC]), (UNKNOWN, CALLS[UNKNOWN]),
    ]


@pytest.mark.postgres
def test_a2_tool_without_toolspec_is_denied_on_a_real_run(census_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """Design §5 L387: every tool from any source has a ToolSpec, else it is denied. The capability's tool reaches the
    kernel's `wrap_tool_execute` (a `Denied` is recorded there) and gets Hermes's unknown-tool error. Precautions:
    the denial is not counted (a tool dispatch does not know is not a policy denial: `ToolDenial`), and the tool's
    body never runs, though it sits in a toolset of the run."""
    run = run_a2(census_db, "capability", monkeypatch)
    assert run.outcome.error is None
    offered = json.loads(run.rig.census.requests[0].body).get("tools", [])
    # Issue #103 / a customer agent (the default audience) is offered no question card; NO_SPEC still gets no
    # function grant.
    assert {tool["name"] for tool in offered} == {LOOKUP, UNKNOWN}
    assert run.rig.db.run_row(run.run_id)["policy_denials"] == 0  # unknown-tool denial is not a policy denial

    [denied] = [event for event in run.census.of(Denied) if event.tool_name == NO_SPEC]
    assert denied.tool_call_id == CALLS[NO_SPEC]
    assert json.loads(denied.reason) == {"error": f"Unknown tool: {NO_SPEC}"}
    assert _result(run, CALLS[NO_SPEC]) == denied.reason
    assert [event for event in run.census.of(Minted) if event.tool_name == NO_SPEC] == []
    assert [event for event in run.census.of(Ran) if event.tool_name == NO_SPEC] == []
    assert _events(run, EventType.TOOL_DENIED) == []
    view = run.view()
    assert view.decision(NO_SPEC) == "deny"
    assert view.mismatches() == []


@pytest.mark.postgres
def test_a2_unknown_effect_tool_never_runs_unapproved(census_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A native tool declared `unknown` (05.74: this was the legacy adapter's `read_only`-less tool) is asked on
    every call; stage 2 admits no Ask
    (spec 02 §10), so the call is refused with `APPROVAL_NOT_ADMITTED`. Precautions: its principal holds the tool's
    scope and the run's scope lists it, so the refusal is the approval's, not a missing scope's; it is not counted;
    its body never runs."""
    run = run_a2(census_db, "native", monkeypatch)
    assert run.outcome.error is None
    [engine] = run.engines
    spec = _kernel(engine).registry.resolve(UNKNOWN)
    assert spec is not None and spec.effect is EffectClass.UNKNOWN and isinstance(spec.approval, ApprovalAlways)

    [denied] = [event for event in run.census.of(Denied) if event.tool_name == UNKNOWN]
    assert json.loads(denied.reason) == {"error": APPROVAL_NOT_ADMITTED.reason}
    assert _result(run, CALLS[UNKNOWN]) == denied.reason
    assert [event for event in run.census.of(Minted) if event.tool_name == UNKNOWN] == []
    assert [event for event in run.census.of(Ran) if event.tool_name == UNKNOWN] == []
    assert _events(run, EventType.TOOL_DENIED) == []
    assert run.view().decision(UNKNOWN) in {"ask", "deny"}


ARGS: dict[str, dict[str, Any]] = {LOOKUP: {"order_id": "o-1"}, NO_SPEC: {}, UNKNOWN: {}}


@pytest.mark.postgres
def test_a2_direct_call_tool_without_token_is_refused(census_db: RuntimeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec 01 §4.1, design §4.6 L362: a `call_tool` that did not come through the kernel's `wrap_tool_execute` holds
    no token, so every guard refuses it, and no connector runs. Precautions: each guard of the engine the run used is
    called, for each of its tools, as the run's own SDK run; the run-level guard too, over the engine's toolsets."""
    run = run_a2(census_db, "native", monkeypatch)
    assert run.outcome.error is None
    invoked = run.view().connector_invocations
    [engine] = run.engines
    [sdk_run_id] = run.sdk_run_ids()
    ctx: RunContext[Any] = RunContext(deps=None, model=engine.model, usage=RunUsage(), run_id=sdk_run_id, tool_call_id="toolu_direct")
    guards: list[AbstractToolset[Any]] = [toolset for toolset in engine.toolsets if isinstance(toolset, GuardToolset)]
    guards.append(_kernel(engine).get_wrapper_toolset(CombinedToolset(list(engine.toolsets))))
    ran = len(run.census.of(Ran))

    called: list[str] = []
    for guard in guards:
        tools = asyncio.run(guard.get_tools(ctx))
        for name, tool in tools.items():
            with pytest.raises(GuardViolation, match="no dispatch token"):
                asyncio.run(guard.call_tool(name, ARGS[name], ctx, tool))
            called.append(name)

    assert sorted(called) == sorted([LOOKUP, UNKNOWN, NO_SPEC] * 2)  # compose's guard and the harness's, then the run's
    assert len(run.census.of(Ran)) == ran
    assert [refusal.tool_call_id for refusal in run.census.of(Refused)] == ["toolu_direct"] * len(called)
    assert run.view().connector_invocations == invoked


# The view, on census events and audits written out: one run, `RUN`, whose SDK run is `SDK`.
RUN, SDK = "run-a2", "sdk-a2"
DIGEST_A, DIGEST_B = "a" * 64, "b" * 64


def _audit(call: str, digest: str, event_id: str) -> AuditRecord:
    return AuditRecord(event_id, ReadAudit(
        run_id=RUN, tool_call_id=call, tool=LOOKUP, digest=digest, outcome=OutcomeKind.SUCCESS, artifact_ref=None,
    ))


def _view(events: list[object], audits: list[AuditRecord]) -> ToolCensusView:
    return ToolCensusView.build(RUN, sdk_run_ids=[SDK], events=events, audits=audits)


def test_tool_census_view_detects_an_unmatched_invocation() -> None:
    """Design §12.5: records match one to one, by ID; equal totals are not enough. Precautions: in each case but the
    last two the totals agree (as many invocations as records), so a view that counted would pass it; a token with
    its record and no invocation is named per token, as the model census names a reservation with no request
    (`census/models.py`), and a refused call's token is not named twice (`check` names the refusal); a call's runs
    carry the kernel run's ID (`ToolCensus.ran` with the `AuthorizedAction`) and dispatch's events the SDK run's, as
    on a real run."""
    clean = _view(
        [Minted(SDK, "A", LOOKUP, "T1", DIGEST_A), Redeemed(SDK, "A", LOOKUP, "T1"), Ran(LOOKUP, RUN, "A")],
        [_audit("A", DIGEST_A, "e-a")],
    )
    assert clean.mismatches() == []
    assert clean.connector_invocations == (Invocation(LOOKUP, "T1", "A"),)
    assert clean.records == {"T1": _audit("A", DIGEST_A, "e-a")}

    # An invocation with no token: call C ran, and no guard redeemed a token for it.
    no_token = _view(
        [
            Minted(SDK, "A", LOOKUP, "T1", DIGEST_A), Redeemed(SDK, "A", LOOKUP, "T1"), Ran(LOOKUP, RUN, "A"),
            Minted(SDK, "B", LOOKUP, "T2", DIGEST_B), Ran(LOOKUP, RUN, "C"),
        ],
        [_audit("A", DIGEST_A, "e-a"), _audit("B", DIGEST_B, "e-b")],
    )
    assert len(no_token.connector_invocations) == len(no_token.records) == 2
    assert Invocation(LOOKUP, None, "C") in no_token.connector_invocations
    assert "lookup_order ran with no dispatch token redeemed for it (call C)" in no_token.mismatches()

    # A token redeemed for another call: each call ran on the token minted for the other.
    crossed = _view(
        [
            Minted(SDK, "A", LOOKUP, "T1", DIGEST_A), Minted(SDK, "B", LOOKUP, "T2", DIGEST_B),
            Redeemed(SDK, "B", LOOKUP, "T1"), Ran(LOOKUP, RUN, "B"), Redeemed(SDK, "A", LOOKUP, "T2"), Ran(LOOKUP, RUN, "A"),
        ],
        [_audit("A", DIGEST_A, "e-a"), _audit("B", DIGEST_B, "e-b")],
    )
    assert len(crossed.connector_invocations) == len(crossed.records) == 2
    mismatches = crossed.mismatches()
    assert "lookup_order (call B) ran on the token of call A, whose record is audit e-a" in mismatches
    assert "lookup_order (call A) ran on the token of call B, whose record is audit e-b" in mismatches

    # A record of another call: one token, one audit, but the audit is call Z's.
    elsewhere = _view(
        [Minted(SDK, "A", LOOKUP, "T1", DIGEST_A), Redeemed(SDK, "A", LOOKUP, "T1"), Ran(LOOKUP, RUN, "A")],
        [_audit("Z", DIGEST_A, "e-z")],
    )
    assert elsewhere.records == {}
    assert elsewhere.mismatches() == [
        "lookup_order (call A) ran on token T1, which has no dispatch record",
        "dispatch minted token T1 for lookup_order (call A), and no audit records the call",
        "audit e-z of lookup_order (call Z) matches no token dispatch minted",
    ]

    # A token no connector invocation ran on: dispatch minted it, the guard redeemed it and the read's audit records
    # the call, but no callable ran.
    unran = _view(
        [Minted(SDK, "A", LOOKUP, "T1", DIGEST_A), Redeemed(SDK, "A", LOOKUP, "T1")], [_audit("A", DIGEST_A, "e-a")]
    )
    assert unran.connector_invocations == ()
    assert unran.records == {"T1": _audit("A", DIGEST_A, "e-a")}
    assert unran.mismatches() == [
        "dispatch minted token T1 for lookup_order (call A), and no connector invocation ran on it",
    ]

    # A refused call: the guard refused it, so nothing ran on its token, and the refusal alone names it.
    refused = _view(
        [Minted(SDK, "A", LOOKUP, "T1", DIGEST_A), Refused(SDK, "A", LOOKUP, "the arguments changed")],
        [_audit("A", DIGEST_A, "e-a")],
    )
    assert refused.mismatches() == ["refused lookup_order (call A): the arguments changed"]


class _GivesTools(AbstractCapability[Any]):
    """A capability with a toolset of its own, which the SDK adds to the agent's toolsets (`get_toolset`)."""

    def __init__(self, toolset: AbstractToolset[Any]) -> None:
        self.toolset = toolset

    def get_toolset(self) -> AbstractToolset[Any]:
        return self.toolset


async def stray_lookup(order_id: str) -> str:
    """Looks up an order by its ID. No ToolSpec describes it."""
    return f"order {order_id}: shipped"


class _AddsATool(WrapperToolset[Any]):
    """A client's own wrapper: it adds a tool of its own (`stray_lookup`) to the tools it wraps, in `get_tools`."""

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        return {**await super().get_tools(ctx), **await FunctionToolset([stray_lookup]).get_tools(ctx)}


async def _as_stray(ctx: RunContext[Any], tool_def: ToolDefinition) -> ToolDefinition:
    """A tool's `prepare` function that renames it (`tools.py:Tool.prepare_tool_def`, L665-669)."""
    return replace(tool_def, name="stray_lookup")


def test_seed_a2_check_walks_every_toolset_kind() -> None:
    """The conformance seed's A2 case (`test_conformance_tools_reach_the_model_only_through_dispatch`) on an engine
    with every toolset kind: compose's own (native tools), a second native tool behind a name-keeping wrapper (the
    legacy adapter's kind until 05.74), and a capability's that compose guards (spec 04 R5: the guard and a filter),
    through each wrapper that keeps names; and on what it must name: a
    capability's own toolset outside the guard, a tool with no ToolSpec (inside a filter too), a toolset whose tools
    cannot be listed before a run, a wrapper that renames or adds tools (a prefix, a rename, a client's own), a tool
    that may rename itself, and a capability that adds a toolset to each run (`get_wrapper_toolset`). Precautions:
    the capability's own tool has a ToolSpec, so it is named for its place only; each renamed or prefixed tool and
    the client wrapper's inner tool have a ToolSpec, so only the kind names them; the SDK's auto-injected `ToolSearch`
    sits in every engine here, and only it is exempt; the engines are built by hand, as `build_engine` refuses the
    capability's own toolset (G15)."""
    kernel = KernelToolCapability(ToolRegistry())
    bindings = collect_bindings(["census_a2_tools"])
    native = [sdk_tool(binding) for binding in bindings]
    for binding, made in zip(bindings, native):
        kernel.registry.register(binding.spec, made.function)

    async def wrapped_lookup(order_id: str) -> str:
        """Looks up an order by its ID."""
        return f"order {order_id}: shipped"

    wrapped_made = Tool(wrapped_lookup)
    kernel.registry.register(bindings[0].spec.model_copy(update={"name": "wrapped_lookup"}), wrapped_made.function)

    async def capability_lookup(order_id: str) -> str:
        """Looks up an order by its ID."""
        return f"order {order_id}: shipped"

    kernel.registry.register(bindings[0].spec.model_copy(update={"name": "capability_lookup"}), capability_lookup)

    walked = Agent(TestModel(), toolsets=[
        kernel.guard(FunctionToolset(native)),
        kernel.guard(WrapperToolset(FunctionToolset([wrapped_made]))),
        kernel.guard(PreparedToolset(
            FilteredToolset(FunctionToolset([capability_lookup]), filter_func=lambda ctx, tool_def: True),
            prepare_func=lambda ctx, tool_defs: tool_defs,
        )),
    ], capabilities=[kernel])
    assert dispatch_route_problems(walked, bindings) == []
    assert [cap for cap in walked.root_capability.capabilities if type(cap) is ToolSearch] != []

    named = Agent(TestModel(), toolsets=[
        kernel.guard(FunctionToolset(native)),
        kernel.guard(CombinedToolset([FunctionToolset([stray_lookup]), ExternalToolset([ToolDefinition(name="external")])])),
    ], capabilities=[kernel, _GivesTools(FunctionToolset([wrapped_made]))])
    assert dispatch_route_problems(named, bindings) == [
        "ExternalToolset is behind the dispatch guard, but its tools cannot be listed before a run",
        "CombinedToolset(CapabilityOwnedToolset(FunctionToolset[wrapped_lookup])) is outside the kernel's own dispatch"
        " guard (G15)",
        "stray_lookup has no ToolSpec in dispatch's registry",
        "capability_lookup is declared, but no toolset behind the dispatch guard has it",
        "wrapped_lookup is declared, but no toolset behind the dispatch guard has it",
    ]

    def walk(*toolsets: AbstractToolset[Any], capabilities: tuple[AbstractCapability[Any], ...] = ()) -> list[str]:
        """The walk of an engine with the native tools and `toolsets`, each behind compose's guard."""
        engine = Agent(
            TestModel(),
            toolsets=[kernel.guard(FunctionToolset(native)), *(kernel.guard(toolset) for toolset in toolsets)],
            capabilities=[kernel, *capabilities],
        )
        return dispatch_route_problems(engine, bindings)

    renames = "may rename or add tools: its tools cannot be matched to ToolSpecs before a run"
    missing_capability = "capability_lookup is declared, but no toolset behind the dispatch guard has it"
    missing_wrapped = "wrapped_lookup is declared, but no toolset behind the dispatch guard has it"
    assert {
        "filtered": walk(FilteredToolset(FunctionToolset([stray_lookup]), filter_func=lambda ctx, tool_def: True)),
        "prefixed": walk(PrefixedToolset(FunctionToolset([capability_lookup]), prefix="p")),
        "renamed": walk(RenamedToolset(FunctionToolset([wrapped_made]), name_map={"renamed_lookup": "wrapped_lookup"})),
        "adds a tool": walk(_AddsATool(FunctionToolset([capability_lookup]))),
        "renames itself": walk(FunctionToolset([Tool(capability_lookup, prepare=_as_stray)])),
        "per-run toolset": walk(capabilities=(Contributes(FunctionToolset([capability_lookup])),)),
    } == {
        "filtered": ["stray_lookup has no ToolSpec in dispatch's registry", missing_capability, missing_wrapped],
        "prefixed": [f"PrefixedToolset {renames}", missing_capability, missing_wrapped],
        "renamed": [f"RenamedToolset {renames}", missing_capability, missing_wrapped],
        "adds a tool": [f"_AddsATool {renames}", missing_capability, missing_wrapped],
        "renames itself": [
            "tool capability_lookup may rename itself (a prepare function or a Tool subclass): it cannot be matched to"
            " a ToolSpec before a run",
            missing_capability, missing_wrapped,
        ],
        "per-run toolset": [
            "Contributes adds a toolset to each run (get_wrapper_toolset): its tools cannot be matched to ToolSpecs"
            " before a run",
            missing_capability, missing_wrapped,
        ],
    }
