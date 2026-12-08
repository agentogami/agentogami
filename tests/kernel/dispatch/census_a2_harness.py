"""The A2 runs (work item 02.76; spec 02 dispatch-policy §6 A2; design §13.2 L1365, I3): real runs of
`execute_harness.Rig` (the real `Composer`, budget and runtime, `execute` on Postgres, and the census transport's
scripted model as the only fake), with the 02.70 `ToolCensus` as dispatch's observer and one source of tools per
run. Each run's model calls `lookup_order` (a free READ), `no_toolspec` (a tool dispatch has no `ToolSpec` for) and
`unknown_effect` (an UNKNOWN tool), one call per turn, then answers.

The sources (`SOURCES`):
- `native`: the composition's own tools, `census_a2_tools`, under the `act` profile, which admits an UNKNOWN tool
  at assembly (`assist` refuses it: `unclassified-under-assist`, 02.92);
- `capability`: declared CapabilityParts toolsets, behind compose's own guard and name filter (04.03).

For the capability source, the harness hands the real `build_engine` the same parts as compose (`building_with`): each
tool's ToolSpec in the kernel's registry and capability ToolsetBindings behind a declared-name filter (05.74 retired the
`legacy` source, the 02.72 adapter's, with the adapter). The no-ToolSpec tool is a separate deliberate census
injection, as in the reference harness.
Everything else is the real Composer's: the snapshot, the models, the kernel capability, the guards, the checks at
assembly and at run start.

A capability's own `get_wrapper_toolset` is refused recursively at assembly (04.03); `Contributes` remains only
as the conformance seed's negative probe. The full descriptor assembly path is proved by the actual reference
A2 capability case and T04.03, while these cases retain their scoped PG audit/token/body matching assertions.

`no_toolspec` is in a toolset of its own beside the native tools, which `build_engine` guards like
any other, and in the capability's toolset beside its tools; no source registers a ToolSpec for it.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_KERNEL_TESTS = Path(__file__).resolve().parents[1]
for _folder in ("runtime", "compose"):
    if str(_KERNEL_TESTS / _folder) not in sys.path:
        sys.path.insert(0, str(_KERNEL_TESTS / _folder))

import census_a2_tools  # noqa: E402 - compose imports `tools.modules` by path; it must be importable
import pytest  # noqa: E402
from census_a2_tools import LOOKUP, UNKNOWN  # noqa: E402
from execute_harness import Call, Outcome, Probe, Rig, Turn  # noqa: E402
from pydantic_ai import Agent, RunContext, Tool  # noqa: E402
from pydantic_ai.capabilities import AbstractCapability  # noqa: E402
from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, FilteredToolset, FunctionToolset  # noqa: E402
from runtime_harness import RuntimeDb  # noqa: E402

import agentogami.kernel.compose.composer as composer_module  # noqa: E402
from agentogami.contracts import AssembledAgent, CapabilityParts, Scope, SpecRef, ToolSpec, ToolsetBinding  # noqa: E402
from agentogami.kernel.compose.engine import build_engine  # noqa: E402
from agentogami.kernel.dispatch import KernelToolCapability  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census import ToolCensus, ToolCensusView, tool_census  # noqa: E402

NO_SPEC = "no_toolspec"
SOURCES = ("native", "capability")
CALLS = {LOOKUP: "toolu_lookup", NO_SPEC: "toolu_no_spec", UNKNOWN: "toolu_unknown"}
"""Each scripted call's ID."""
SCOPES = frozenset({"tools.read", "tools.write"})
"""The principal's scopes: those of `lookup_order` and `unknown_effect`, so that policy asks about the second
 instead of denying it for a scope it lacks."""


def script() -> list[Turn]:
    """The model's turns: one call per turn, then the answer."""
    return [
        Turn(calls=(Call(LOOKUP, {"order_id": "o-1"}, id=CALLS[LOOKUP]),)),
        Turn(calls=(Call(NO_SPEC, {}, id=CALLS[NO_SPEC]),)),
        Turn(calls=(Call(UNKNOWN, {}, id=CALLS[UNKNOWN]),)),
        Turn(text="Order o-1 has shipped."),
    ]


@dataclass
class CensusDeps(Probe):
    """The client deps: a `Probe`, as `Rig` expects, holding the run's tool census for the native tools."""

    census: ToolCensus = field(default_factory=ToolCensus)


@dataclass
class Parts:
    """What a source adds to the agent the real Composer builds: `registered`, a ToolSpec and its function each, in
    the kernel's registry; `toolsets`, handed to `build_engine`, which guards each; `capabilities`, the client's."""

    registered: list[tuple[ToolSpec, Callable[..., Any]]] = field(default_factory=list)
    toolsets: list[AbstractToolset[Any]] = field(default_factory=list)
    capabilities: list[AbstractCapability[Any]] = field(default_factory=list)


class Contributes(AbstractCapability[Any]):
    """A test capability that adds its own toolset to each run, beside the run's toolset (`get_wrapper_toolset`).
    The kernel capability is first, so its wrapper, the run-level guard, is outermost around this one
    (pydantic_ai 1.107.1 `capabilities/combined.py:194-202`)."""

    def __init__(self, own: AbstractToolset[Any]) -> None:
        self.own = own

    def get_wrapper_toolset(self, toolset: AbstractToolset[Any]) -> AbstractToolset[Any]:
        return CombinedToolset([toolset, self.own])


def no_toolspec(census: ToolCensus) -> Tool[Any]:
    """A tool that no source registers a ToolSpec for."""

    async def no_toolspec(ctx: RunContext[Any]) -> str:
        """Does something no ToolSpec describes."""
        census.ran(NO_SPEC, ctx)
        return "ran"

    return Tool(no_toolspec, takes_ctx=True)


def capability_tools(census: ToolCensus) -> list[Tool[Any]]:
    """The capability's toolset: SDK tools, which tell the census their run with their own `RunContext`."""

    async def lookup_order(ctx: RunContext[Any], order_id: str) -> str:
        """Looks up an order by its ID."""
        census.ran(LOOKUP, ctx)
        return f"order {order_id}: shipped"

    async def unknown_effect(ctx: RunContext[Any]) -> str:
        """Does something nobody classified."""
        census.ran(UNKNOWN, ctx)
        return "done"

    return [Tool(lookup_order, takes_ctx=True), Tool(unknown_effect, takes_ctx=True), no_toolspec(census)]


def source(name: str, census: ToolCensus) -> tuple[tuple[str, ...], Callable[[KernelToolCapability], Parts]]:
    """The spec's `tools.modules` for source `name`, and what it adds to the agent (`Parts`), given the kernel."""
    if name == "native":
        return ("census_a2_tools",), lambda kernel: Parts(toolsets=[FunctionToolset([no_toolspec(census)])])
    if name == "capability":

        def capability(kernel: KernelToolCapability) -> Parts:
            tools = capability_tools(census)
            specs = [census_a2_tools.lookup_order.spec, census_a2_tools.unknown_effect.spec]
            declared = CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset(tools[:2]), specs=tuple(specs)),))
            binding = declared.toolsets[0]
            names = frozenset(spec.name for spec in binding.specs)
            return Parts(
                registered=[(spec, made.function) for spec, made in zip(specs, tools)],
                toolsets=[FilteredToolset(binding.toolset, lambda ctx, tool: tool.name in names),
                          FunctionToolset([tools[2]])],
            )

        return (), capability
    raise ValueError(f"no A2 source {name!r}")


def building_with(parts_of: Callable[[KernelToolCapability], Parts]) -> Callable[..., Agent[Any, Any]]:
    """compose's `build_engine`, handed a source's parts as well (see the module docstring)."""

    def build(*, kernel: KernelToolCapability, toolsets: Any = (), capabilities: Any = (), **rest: Any) -> Agent[Any, Any]:
        parts = parts_of(kernel)
        for spec, fn in parts.registered:
            kernel.registry.register(spec, fn)
        return build_engine(
            kernel=kernel,
            toolsets=[*toolsets, *parts.toolsets],
            capabilities=[*capabilities, *parts.capabilities],
            **rest,
        )

    return build


class Keeping:
    """The composer, keeping each engine it assembles (`engines`) for a test to read after the run."""

    def __init__(self, composer: Any) -> None:
        self.composer = composer
        self.engines: list[Agent[Any, Any]] = []

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        assembled = await self.composer.assemble(spec_ref)
        self.engines.append(assembled.engine)
        return assembled


@dataclass
class A2Run:
    """One A2 run: its deployment, its outcome, the census dispatch told, and the engines the composer assembled."""

    rig: Rig
    outcome: Outcome
    census: ToolCensus
    engines: list[Agent[Any, Any]]

    @property
    def run_id(self) -> str:
        return self.outcome.lease.run_id

    def view(self, scope: Scope | None = None) -> ToolCensusView:
        """The run's tool census (`agentogami.testing.census.tool_census`), read in the run's own scope, or in
        `scope`."""
        lease = self.outcome.lease
        return self.rig.db.run(
            lambda engine: tool_census(SqlUnitOfWorkFactory(engine), scope or lease.scope, lease.run_id, self.census)
        )

    def sdk_run_ids(self) -> list[str]:
        return [row["sdk_run_id"] for row in self.rig.db.segments(self.run_id) if row["sdk_run_id"] is not None]


def run_a2(db: RuntimeDb, name: str, monkeypatch: pytest.MonkeyPatch) -> A2Run:
    """One real run of source `name` (see the module docstring)."""
    deps = CensusDeps()
    # `unknown_effect` asks on every call and the run never decides it, so the run shows dispatch denying it. That is
    # a spec `validate` now refuses (no reviewer rule); the harness hands it past validate, as before.
    from agentogami.kernel.compose import validation
    monkeypatch.setattr(validation, "_RULES", tuple(r for r in validation._RULES if r[0] != "write-without-reviewer"))
    modules, parts_of = source(name, deps.census)
    monkeypatch.setattr(composer_module, "build_engine", building_with(parts_of))
    rig = Rig(
        db, script(), allowed_tools=frozenset({LOOKUP, UNKNOWN}), tools=modules, scopes=SCOPES, profile="act",
        probe=deps, observer=deps.census,
    )
    kept: list[Keeping] = []

    def keeping(composer: Any) -> Keeping:
        kept.append(Keeping(composer))
        return kept[-1]

    outcome = rig.execute("look up order o-1", assembler=keeping)
    return A2Run(rig, outcome, deps.census, [engine for keeper in kept for engine in keeper.engines])
