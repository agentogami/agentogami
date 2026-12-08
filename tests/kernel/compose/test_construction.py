"""T02.93: construction conformance in production (compose-context.md section 5 row 02.93; design section 4.1
L225, L238-239, section 4.5 L349-353, I1 L522, A3 L1366; spec 01 App. A.2 G1-G15).

- `test_only_assemble_yields_a_runnable_agent`: `Composer.check`, runtime's run-start check, accepts the agent
  `assemble` built and refuses with `GovernanceBypass` (a run start that skips the governed path; a spec
  refused at build is `SpecRejected`) a hand-built `Agent`, an agent `build_engine` built around another kernel
  capability, and the assembled agent once a capability with a node hook is spliced into it, its
  `end_strategy` is changed after assembly (only the production check sees those two) or the kernel capability
  is replaced by another of its type (first by type, not by identity).
- `test_kernel_capability_first_whatever_the_client_asks`: the composition report lists `agentogami.kernel` first
  and the model guard last, names the governed model, the guarded toolset and the client scan; a client
  capability that asks to be outermost still sorts after the kernel, and one that claims to wrap every
  capability makes a cycle, refused.
- `test_composition_report_scans_the_client_off_the_loop`: `Composer.composition_report` runs the client scan in
  a thread, never on the event loop.
- `test_production_check_matches_the_seams_check`: every composition the seams' check refuses (T01.17's
  `ROUTES`, built here on compose's own parts by putting `_compose` in place of the seams' `_build`) is refused
  by the production check for the same reason, in the seams' words, but for what production refuses on purpose
  for another reason (`_production_reason`); the words are the seams' check's own on the same composed agent.
  The six-row cases `ROUTES` does not repeat, what production refuses beyond the seams (a subclass of the SDK's
  drain capability among them), and the compositions both accept are `EXTRA`.
- `test_scan_flags_ui_and_run_entry_points`: one planted call per entry point the row names (the AG-UI and
  Vercel adapters' `dispatch_request`, `run_stream_native`, `AGUIApp(...)`, `create_web_app(...)`,
  `run_mcp_servers(...)`, the `to_*` methods), a `**` and a `*` splat, clean calls passing, and every replacing
  argument in the pinned SDK's own signatures.
- `test_client_scan_flags_imports_and_patches`: A3's modules (`import pydantic_ai.models`, `agentogami.x = 1`), a
  `monkeypatch.setattr("agentogami...")` in a client's test, `from agentogami.kernel import ...`, an aliased
  `import pydantic_ai.models as m`, a star import from `pydantic_ai` or `agentogami`, and the other forms; a
  module that imports only `agentogami.api` passes, a file that does not parse fails closed.
- `test_client_scan_skips_virtualenvs_and_site_packages`: a folder holding `pyvenv.cfg`, whatever its name, and
  any folder named `site-packages`, are not the client's code.
- `test_production_scan_matches_the_seams_scan`: the production `scan_file` answers exactly as T01.17's does
  over the seams' own sources (`SCAN_FINDS`, `SCAN_PASSES`, `PLANTED`).
- `test_production_scan_clears_agentogami`: the production scan finds nothing in `agentogami/` outside `testing/`.

The postgres tests use `compose_db` (a migrated schema of their own); the rest need no database.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from compose_harness import AGENT_YAML, BudgetDb, composer
from pydantic_ai import Agent
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, Hooks
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.ui import UIAdapter
from pydantic_ai.ui._web.app import create_web_app  # the SDK's web app factory (its module is private)
from sqlalchemy.ext.asyncio import AsyncEngine

import agentogami
from agentogami.contracts import GovernanceBypass, RunDeps, SpecRejected
from agentogami.kernel.compose import Composer, build_engine, load_agent_spec
from agentogami.kernel.compose import composer as composer_module
from agentogami.kernel.compose.construction import check_composition, composition_report
from agentogami.kernel.compose.scan import scan_client, scan_file, scan_tree
from agentogami.kernel.context.tools import ToolExposure
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability, ToolRegistry
from agentogami.kernel.gateway import ModelGuard
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.testing.seams import SeamRecorder
from agentogami.testing.seams import check_composition as seams_check_composition

# The seams' construction tests (01.17), for their routes and fault fixtures: pytest puts a test folder on
# `sys.path` only while it collects that folder (as compose_harness.py does for the budget tests).
_SEAMS = str(Path(__file__).resolve().parents[2] / "seams")
if _SEAMS not in sys.path:
    sys.path.insert(0, _SEAMS)

import test_seam_6_construction as seams  # noqa: E402


def _refusals(error: pytest.ExceptionInfo[SpecRejected]) -> str:
    return " | ".join(str(item) for item in error.value.report["refusals"])  # type: ignore[index]


def _said(error: pytest.ExceptionInfo[GovernanceBypass]) -> str:
    """What a run-start refusal says: its refusals, joined (`Composer.check`)."""
    return str(error.value)


@dataclass
class _NodeHook(AbstractCapability[Any]):
    """A capability with a node hook (G13)."""

    async def wrap_node_run(self, ctx: Any, *, node: Any, handler: Any) -> Any:
        return await handler(node)


class _Outermost(AbstractCapability[Any]):
    """A client capability that asks to be outermost, as the SDK's own outermost ones do."""

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost")


class _Rival(AbstractCapability[Any]):
    """A client capability that claims to wrap every other one, as the kernel capability does."""

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost", wraps=(AbstractCapability,))


# --------------------------------------------------------------------------------------------
# Only assemble yields a runnable agent, and the kernel capability stays first
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_only_assemble_yields_a_runnable_agent(compose_db: BudgetDb, example_tools: None) -> None:
    async def go(engine: AsyncEngine) -> tuple[Composer, Agent[Any, Any]]:
        made = composer(SqlUnitOfWorkFactory(engine))
        assembled = await made.assemble(await made.register(load_agent_spec(AGENT_YAML)))
        assert isinstance(assembled.engine, Agent)
        return made, assembled.engine

    made, agent = compose_db.run(go)
    made.check(agent)  # the agent assemble built: accepted

    # Agents this composer's `assemble` did not build: one by hand, and compose's own build around another
    # kernel capability.
    by_hand = Agent(TestModel(), deps_type=RunDeps, output_type=[str, DeferredToolRequests])
    rebuilt = build_engine(
        name="rebuilt", model=agent.model, kernel=KernelToolCapability(ToolRegistry()), instructions="x"  # type: ignore[arg-type]
    )
    for stranger in (by_hand, rebuilt):
        with pytest.raises(GovernanceBypass) as refused:
            made.check(stranger)
        assert "not an agent this composer assembled" in _said(refused)

    # The assembled agent, changed after assembly where its first and last capabilities still hold: the
    # production check refuses it at run start.
    top = agent.root_capability.capabilities
    top.insert(1, _NodeHook())
    with pytest.raises(GovernanceBypass) as refused:
        made.check(agent)
    assert "_NodeHook implements wrap_node_run" in _said(refused)
    top.pop(1)
    agent.end_strategy = "graceful"
    with pytest.raises(GovernanceBypass) as refused:
        made.check(agent)
    assert "end_strategy is 'graceful'" in _said(refused)
    agent.end_strategy = "early"
    made.check(agent)  # as assembled again: accepted

    # The kernel capability replaced by another of its type: first by type, not by identity (G12).
    kernel = top[0]
    top[0] = KernelToolCapability(ToolRegistry())
    with pytest.raises(GovernanceBypass) as refused:
        made.check(agent)
    assert "the kernel capability is not a top-level capability" in _said(refused)
    top[0] = kernel
    made.check(agent)  # as assembled again: accepted


@pytest.mark.postgres
def test_kernel_capability_first_whatever_the_client_asks(
    compose_db: BudgetDb, example_tools: None, tmp_path: Path
) -> None:
    (tmp_path / "client_tools.py").write_text("from agentogami.api import ToolSpec, tool\n", encoding="utf-8")

    async def go(engine: AsyncEngine) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine))
        ref = await made.register(load_agent_spec(AGENT_YAML))
        return await made.composition_report(ref, client_root=tmp_path), (await made.assemble(ref)).engine

    report, agent = compose_db.run(go)
    assert report.capabilities[0] == "agentogami.kernel"
    assert report.capabilities[-2:] == ("agentogami.kernel.context.tools.ToolExposure", "agentogami.kernel.gateway.guard.ModelGuard")
    assert report.model == "claude-sonnet-4-6"
    assert report.toolsets == ("GuardToolset(FunctionToolset[text.word_count])",)
    assert report.client is not None and report.client.ok and report.client.problems == ()

    # A client capability that asks to be outermost sorts after the kernel capability (G12).
    fresh = KernelToolCapability(ToolRegistry())
    pushed = build_engine(name="pushed", model=agent.model, kernel=fresh, capabilities=[_Outermost()], instructions="x")
    pushed_report = composition_report(pushed, fresh)
    assert pushed_report.capabilities[0] == "agentogami.kernel"
    assert any(label.endswith("._Outermost") for label in pushed_report.capabilities[1:])
    guard = pushed.root_capability.capabilities[-1]
    assert isinstance(guard, ModelGuard)
    assert check_composition(pushed, fresh, guard) == []
    # One that claims to wrap every capability too: a cycle, refused.
    with pytest.raises(SpecRejected) as refused:
        build_engine(name="rival", model=agent.model, kernel=KernelToolCapability(ToolRegistry()),  # type: ignore[arg-type]
                     capabilities=[_Rival()], instructions="x")
    assert "order" in _refusals(refused)


@pytest.mark.postgres
def test_composition_report_scans_the_client_off_the_loop(
    compose_db: BudgetDb, example_tools: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client scan reads files, so `composition_report` runs it in a thread, never on the loop."""
    (tmp_path / "client_tools.py").write_text("from agentogami.api import ToolSpec, tool\n", encoding="utf-8")
    scanned: list[Path] = []
    real = composer_module.scan_client

    def spy(root: Path) -> Any:
        with pytest.raises(RuntimeError):  # this thread runs no event loop
            asyncio.get_running_loop()
        scanned.append(root)
        return real(root)

    monkeypatch.setattr(composer_module, "scan_client", spy)

    async def go(engine: AsyncEngine) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine))
        ref = await made.register(load_agent_spec(AGENT_YAML))
        asyncio.get_running_loop()  # the caller does run on a loop
        return await made.composition_report(ref, client_root=tmp_path)

    report = compose_db.run(go)
    assert scanned == [tmp_path]
    assert report.client is not None and report.client.ok


# --------------------------------------------------------------------------------------------
# The production check refuses what the seams' check refuses
# --------------------------------------------------------------------------------------------


@dataclass
class _Composed:
    """A composition of compose's own parts, and the production check of it."""

    agent: Agent[Any, Any]
    kernel: KernelToolCapability
    model_guard: ModelGuard

    def problems(self) -> list[str]:
        return check_composition(self.agent, self.kernel, self.model_guard)


class _UnplacedKernel(KernelToolCapability):
    """The kernel capability, claiming no place (the seams' `_UnorderedKernel`)."""

    def get_ordering(self) -> CapabilityOrdering | None:
        return None


def _compose(
    *,
    script: Any = None,
    outer: Any = (),
    inner: Any = (),
    kernel_type: Any = None,
    place_kernel: Callable[[Any], Any] | None = None,
    place_model_guard: Callable[[Any], Any] | None = None,
    tool_options: dict[str, Any] | None = None,
    around_guard: Callable[[Any], Any] | None = None,
    extra_toolsets: Any = (),
    model: Callable[[Any], Any] | None = None,
    output_type: Any = None,
    end_strategy: Any = "early",
    **agent_options: Any,
) -> _Composed:
    """The seams' `_build` (tests/seams/test_seam_6_construction.py) on compose's own parts, in
    `build_engine`'s shape (engine.py): the kernel capability, the client's capabilities, the tool exposure
    and the model guard; every toolset in the kernel's guard; data-only output; instrumentation off. The
    seams' knobs plant their faults the same way. Nothing runs, so `script` is unused; `kernel_type` keeps
    only its claim to a place (the kernel is dispatch's own)."""
    kernel = (_UnplacedKernel if kernel_type is seams._UnorderedKernel else KernelToolCapability)(ToolRegistry())
    base = TestModel()
    guard = ModelGuard(kernel.ledger, model=base)
    lookup = kernel.guard(seams._lookup_toolset(SeamRecorder(), **(tool_options or {})))
    agent: Agent[Any, Any] = Agent(
        model(base) if model else base,
        output_type=[str, DeferredToolRequests] if output_type is None else output_type,
        toolsets=[around_guard(lookup) if around_guard else lookup, *(kernel.guard(t) for t in extra_toolsets)],
        capabilities=[
            *outer,
            place_kernel(kernel) if place_kernel else kernel,
            *inner,
            ToolExposure(),
            place_model_guard(guard) if place_model_guard else guard,
        ],
        end_strategy=end_strategy,
        **agent_options,
    )
    if "instrument" not in agent_options:
        agent.instrument = False
    return _Composed(agent, kernel, guard)


def _production_reason(route: str, line: str) -> str:
    """What the production check must say for a line of the seams' check: the same words, but where
    production refuses on purpose for another reason (agentogami/kernel/compose/construction.py)."""
    if line.startswith("Hooks registers"):
        return "Hooks is a Hooks capability"  # every `Hooks` refused (G13): no read of its private registry
    if route == "G2-instrumented-model":
        return "the agent's model is not the model guard's (G1)"  # only compose's GovernedModel runs
    return line


@dataclass
class _GivesTools(AbstractCapability[Any]):
    """A capability with a toolset of its own, which the SDK adds beside compose's toolsets."""

    def get_toolset(self) -> AbstractToolset[Any] | None:
        return seams._lookup_toolset(SeamRecorder())


class _PerRunToolset(FunctionToolset[Any]):
    """A toolset that becomes another one for each run."""

    async def for_run(self, ctx: Any) -> AbstractToolset[Any]:
        return FunctionToolset()


def _drain_subclass() -> _Composed:
    """A subclass of the SDK's auto-injected drain capability that overrides `after_node_run`: the exemption is
    for that exact class, not along its MRO."""
    [drain] = [cap for cap in Agent(TestModel()).root_capability.capabilities if type(cap).__qualname__ == _DRAIN_NAME]

    class _DrainSubclass(type(drain)):  # type: ignore[misc]
        async def after_node_run(self, ctx: Any, *, node: Any, result: Any) -> Any:
            return result

    return _compose(inner=[_DrainSubclass()])


def _kernel_for_run() -> _Composed:
    """The kernel capability answering `for_run` with another capability (the 02.90 review)."""
    composed = _compose()
    other = KernelToolCapability(ToolRegistry())

    async def for_run(ctx: Any) -> Any:
        return other

    object.__setattr__(composed.kernel, "for_run", for_run)
    return composed


def _tool_added() -> _Composed:
    """A tool registered on the SDK's own function toolset after the build, outside the kernel's guard."""
    composed = _compose()
    composed.agent.tool_plain(seams._shout)
    return composed


G15 = "is not inside the kernel's own dispatch guard, outermost (G15)"
_DRAIN_NAME = "PendingMessageDrainCapability"
EXTRA: dict[str, tuple[Callable[[], _Composed], list[str]]] = {
    # T01.17's six-row cases that `ROUTES` does not repeat.
    "auto-injected-outside-the-kernel": (
        lambda: _compose(kernel_type=seams._UnorderedKernel),
        ["ToolSearch sits outside the kernel capability (I1)", "PendingMessageDrainCapability sits outside the kernel capability (I1)"],
    ),
    "requires-approval-tool": (
        lambda: _compose(tool_options={"requires_approval": True}),
        ["tool lookup has requires_approval=True: the SDK defers it before the kernel's hook (G4)"],
    ),
    "output-function": (
        lambda: _compose(output_type=[str, seams._shout]),
        ["output function _shout runs with no tool hook (G5)"],
    ),
    "drain-name-borrowed": (
        lambda: _compose(inner=[seams.PendingMessageDrainCapability()]),
        [f"PendingMessageDrainCapability implements after_node_run: {seams.NODE}"],
    ),
    "drain-subclass": (_drain_subclass, [f"_DrainSubclass implements after_node_run: {seams.NODE}"]),
    # Refused beyond the seams: production relies on what compose guarantees instead of private reads.
    "instrument-None": (lambda: seams._with(_compose(), instrument=None), ["agent.instrument is None"]),
    "Hooks-with-nothing-registered": (lambda: _compose(inner=[Hooks()]), ["Hooks is a Hooks capability"]),
    "kernel-for_run": (_kernel_for_run, ["KernelToolCapability implements for_run"]),
    "another-model": (lambda: seams._with(_compose(), model=TestModel()), ["the agent's model is not the model guard's (G1)"]),
    # The SDK combines the capabilities' toolsets into one (`capabilities/combined.py:145`, `agent/__init__.py:537`).
    "capability-toolset": (lambda: _compose(inner=[_GivesTools()]), [f"CombinedToolset {G15}"]),
    "tool-added-after-the-build": (_tool_added, [f"_AgentFunctionToolset {G15}"]),
    "guard-of-another-ledger": (
        lambda: _compose(around_guard=lambda guard: KernelToolCapability(ToolRegistry()).guard(guard)),
        [f"GuardToolset {G15}"],
    ),
    "run-level-guard-on-a-toolset": (
        lambda: _compose(around_guard=lambda guard: GuardToolset(guard, ledger=guard.ledger, run_level=True)),
        [f"GuardToolset {G15}"],
    ),
    "toolset-for_run": (lambda: _compose(extra_toolsets=[_PerRunToolset()]), ["_PerRunToolset builds its tools for each run"]),
    # Accepted by both.
    "declared-composition": (_compose, []),
    "mcp-toolset-as-compose-builds-it": (lambda: _compose(extra_toolsets=[seams._mcp_toolset()]), []),
    "client-capability-asks-outermost": (lambda: _compose(inner=[_Outermost()]), []),
    "data-only-output": (lambda: _compose(output_type=[seams._Found, DeferredToolRequests]), []),
}


@pytest.mark.parametrize("case", [*seams.ROUTES, *EXTRA])
def test_production_check_matches_the_seams_check(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seams, "_build", _compose)  # the seams' routes, on compose's own parts
    if case in seams.ROUTES:
        built = seams.ROUTES[case][0]()
        # What the seams' check says of this very composition, not the strings its own test expects.
        said = seams_check_composition(built.agent, built.kernel, model_guard=built.model_guard)
        assert said, f"the seams' check refuses nothing in {case}: this case proves nothing"
        wants = [_production_reason(case, line) for line in said]
    else:
        build, wants = EXTRA[case]
        built = build()
    problems = built.problems()
    if not wants:
        assert problems == []
        return
    assert [want for want in wants if not any(want in problem for problem in problems)] == [], problems


# --------------------------------------------------------------------------------------------
# The kernel scan: the UI and run entry points
# --------------------------------------------------------------------------------------------

REPLACES = "the run replaces what compose built (G6)"
SAMPLING = "sets a sampling model on every MCP server, the agent's own when given none (G7)"
ENTRY_POINTS: dict[str, tuple[str, str | None]] = {
    "AGUIAdapter.dispatch_request": (
        "response = AGUIAdapter.dispatch_request(request, agent=agent, model=other)\n",
        f".dispatch_request() passes model: {REPLACES}",
    ),
    "VercelAIAdapter.dispatch_request": (
        "response = VercelAIAdapter.dispatch_request(request, agent=agent, toolsets=[t], capabilities=[c])\n",
        f".dispatch_request() passes toolsets, capabilities: {REPLACES}",
    ),
    "run_stream_native": (
        "stream = adapter.run_stream_native(output_type=ToolOutput(fn), instructions='be brief')\n",
        f".run_stream_native() passes output_type, instructions: {REPLACES}",
    ),
    "AGUIApp": ("app = AGUIApp(agent, output_type=ToolOutput(fn))\n", f"AGUIApp() passes output_type: {REPLACES}"),
    "ag_ui.AGUIApp": ("app = ag_ui.AGUIApp(agent, model=other)\n", f".AGUIApp() passes model: {REPLACES}"),
    "create_web_app": (
        "app = create_web_app(agent, instructions='be brief')\n",
        f"create_web_app() passes instructions: {REPLACES}",
    ),
    "create_web_app-positional": (
        "app = create_web_app(agent, ['openai:gpt-5'], [WebSearchTool()])\n",
        f"create_web_app() passes models, native_tools: {REPLACES}",
    ),
    "run_mcp_servers-model": ("servers = agent.run_mcp_servers(model=other)\n", f".run_mcp_servers() {SAMPLING}"),
    # With no model it sets the agent's own (`agent/__init__.py:2867`, through `set_mcp_sampling_model`).
    "run_mcp_servers": ("servers = agent.run_mcp_servers()\n", f".run_mcp_servers() {SAMPLING}"),
    "to_ag_ui": ("app = agent.to_ag_ui(output_type=ToolOutput(fn))\n", f".to_ag_ui() passes output_type: {REPLACES}"),
    "to_web": ("app = agent.to_web(models=['openai:gpt-5'])\n", f".to_web() passes models: {REPLACES}"),
    "AGUIApp-splat": ("app = AGUIApp(agent, **options)\n", f"AGUIApp() passes **: {REPLACES}"),
    "dispatch_request-splat": (
        "response = AGUIAdapter.dispatch_request(request, agent=agent, **options)\n",
        f".dispatch_request() passes **: {REPLACES}",
    ),
    "create_web_app-star": ("app = create_web_app(agent, *rest)\n", f"create_web_app() passes *: {REPLACES}"),
    # Calls that replace nothing.
    "AGUIApp-clean": ("app = AGUIApp(agent, deps=d, debug=True)\n", None),
    "create_web_app-clean": ("app = create_web_app(agent, deps=d, html_source=path)\n", None),
    "dispatch_request-clean": ("response = AGUIAdapter.dispatch_request(request, agent=agent, deps=d)\n", None),
    "run_stream_native-clean": ("stream = adapter.run_stream_native(deps=d, message_history=h)\n", None),
}
# What puts into a run something compose did not build (the seams' list, with `native_tools`, G8).
REPLACING = ("model", "models", "toolsets", "capabilities", "spec", "output_type", "builtin_tools", "native_tools",
             "instructions")


def _aguiapp_parameters() -> list[str]:
    """`AGUIApp.__init__`'s parameters after `agent`, read from the SDK's source: its module needs the optional
    `ag-ui` extra, which the kernel does not install, so it is parsed and never imported."""
    ui = sys.modules["pydantic_ai.ui"]
    tree = ast.parse((Path(str(ui.__file__)).parent / "ag_ui" / "app.py").read_text(encoding="utf-8"))
    [app] = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == "AGUIApp"]
    [init] = [node for node in app.body if isinstance(node, ast.FunctionDef) and node.name == "__init__"]
    arguments = init.args
    return [arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)][2:]  # not self, agent


def _scan(tmp: Path, source: str) -> list[str]:
    path = tmp / "agentogami" / "module.py"
    path.parent.mkdir(exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return scan_file(path, tmp)


@pytest.mark.parametrize("case", [*ENTRY_POINTS, "sdk-signatures"])
def test_scan_flags_ui_and_run_entry_points(case: str, tmp_path: Path) -> None:
    if case != "sdk-signatures":
        source, why = ENTRY_POINTS[case]
        assert _scan(tmp_path, source) == ([] if why is None else [f"agentogami/module.py:1: {why}"])
        return
    # Every replacing argument of the pinned SDK's UI entry points is flagged, and no other argument is.
    for method in (UIAdapter.dispatch_request, UIAdapter.run_stream_native):
        for name in inspect.signature(method).parameters:
            if name in ("self", "request", "agent", "kwargs", "_deprecated_kwargs"):
                continue
            expected = [f"agentogami/module.py:1: .{method.__name__}() passes {name}: {REPLACES}"] if name in REPLACING else []
            assert _scan(tmp_path, f"adapter.{method.__name__}(request, agent=agent, {name}=value)\n") == expected, name
    for name in inspect.signature(create_web_app).parameters:
        if name in ("agent", "_deprecated_kwargs"):
            continue
        expected = [f"agentogami/module.py:1: create_web_app() passes {name}: {REPLACES}"] if name in REPLACING else []
        assert _scan(tmp_path, f"app = create_web_app(agent, {name}=value)\n") == expected, name
    aguiapp = _aguiapp_parameters()
    assert "output_type" in aguiapp and "debug" in aguiapp, aguiapp  # the constructor was read, not an empty list
    for name in aguiapp:
        expected = [f"agentogami/module.py:1: AGUIApp() passes {name}: {REPLACES}"] if name in REPLACING else []
        assert _scan(tmp_path, f"app = AGUIApp(agent, {name}=value)\n") == expected, name


# --------------------------------------------------------------------------------------------
# The client scan
# --------------------------------------------------------------------------------------------

MODEL = "a client takes no pydantic_ai agent or model: compose builds them (design section 4.5 L353)"
API = "a client imports only agentogami.api, and agentogami.testing in its tests (design section 4.5 L353)"
PATCH = "a client never changes agentogami (design section 4.5 L353)"
CLIENT = {
    "imports_models.py": "import pydantic_ai.models\n",
    "aliased.py": "import pydantic_ai.models as m\nm.X\n",
    "star_imports.py": "from pydantic_ai import *\nfrom agentogami import *\n",
    "patches.py": "agentogami.x = 1\n",
    "uses_kernel.py": "from agentogami.kernel import compose\n",
    "builds_agent.py": "from pydantic_ai import Agent, RunContext\n",
    "imports_a_model_class.py": "from pydantic_ai.models.openai import OpenAIChatModel\n",
    "imports_the_root.py": "import agentogami\n",
    "imports_beside_api.py": "from agentogami import api, contracts\n",
    "reaches.py": "import agentogami.api\n\nagentogami.kernel.compose.Composer\n",
    "sets_attr.py": "from agentogami import api\n\nsetattr(api, 'tool', None)\n",
    "dynamic.py": "import importlib\n\nimportlib.import_module('pydantic_ai.agent')\n",
    "helpers.py": "from agentogami.testing import census\n",  # not a test module: no agentogami.testing
    "broken.py": "def broken(:\n",
    "clean.py": "import agentogami.api\nfrom agentogami import api\nfrom agentogami.api import ToolSpec, tool\nfrom pydantic_ai import RunContext\n",
    "tests/conftest.py": "from agentogami.testing import pytest_plugin\n",
    "tests/test_tools.py": textwrap.dedent(
        """
        import agentogami.testing
        from agentogami.api import tool


        def test_tool(monkeypatch):
            monkeypatch.setattr("agentogami.kernel.compose.engine.check_engine", lambda *args: None)
        """
    ),
    ".venv/lib/vendored.py": "import pydantic_ai.models\n",  # not the client's code
}


def _client(root: Path, files: dict[str, str]) -> Path:
    for rel, source in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


def test_client_scan_flags_imports_and_patches(tmp_path: Path) -> None:
    # A3's two modules.
    a3 = scan_client(_client(tmp_path / "a3", {"imports_models.py": CLIENT["imports_models.py"], "patches.py": CLIENT["patches.py"]}))
    assert {problem.module for problem in a3.problems} == {"imports_models", "patches"} and not a3.ok

    found = scan_client(_client(tmp_path / "client", CLIENT))
    assert not found.ok
    assert [(problem.module, problem.line, problem.why) for problem in found.problems] == [
        ("aliased", 1, f"imports pydantic_ai.models: {MODEL}"),
        ("broken", 1, "cannot be parsed, so the scan cannot clear it"),
        ("builds_agent", 1, f"imports pydantic_ai.Agent: {MODEL}"),
        ("dynamic", 3, f"imports pydantic_ai.agent: {MODEL}"),
        ("helpers", 1, f"imports agentogami.testing: {API}"),
        ("imports_a_model_class", 1, f"imports pydantic_ai.models.openai: {MODEL}"),
        ("imports_beside_api", 1, f"imports agentogami.contracts: {API}"),
        ("imports_models", 1, f"imports pydantic_ai.models: {MODEL}"),
        ("imports_the_root", 1, f"imports agentogami: {API}"),
        ("patches", 1, f"patches agentogami.x: {PATCH}"),
        ("reaches", 3, f"reaches agentogami.kernel: {API}"),
        ("sets_attr", 3, f"patches agentogami.api.tool: {PATCH}"),
        ("star_imports", 1, f"imports pydantic_ai.*: {MODEL}"),
        ("star_imports", 2, f"imports agentogami.*: {API}"),
        ("tests.test_tools", 7, f"patches agentogami.kernel.compose.engine.check_engine: {PATCH}"),
        ("uses_kernel", 1, f"imports agentogami.kernel: {API}"),
    ]
    # Only agentogami.api (and agentogami.testing in a test): clean.
    assert scan_client(_client(tmp_path / "clean", {"tools.py": CLIENT["clean.py"], "tests/conftest.py": CLIENT["tests/conftest.py"]})).ok
    with pytest.raises(NotADirectoryError):
        scan_client(tmp_path / "missing")


def test_client_scan_skips_virtualenvs_and_site_packages(tmp_path: Path) -> None:
    """A folder holding `pyvenv.cfg` is a virtualenv, whatever its name, and `site-packages` is installed code:
    neither is the client's. A folder that only looks like one (no `pyvenv.cfg`) is scanned."""
    vendored = "import pydantic_ai.models\n"
    found = scan_client(_client(tmp_path, {
        "tools.py": "import pydantic_ai.models\n",
        "looks_like_env/client_code.py": "agentogami.x = 1\n",  # no pyvenv.cfg: the client's
        "env/pyvenv.cfg": "home = /usr/bin\n",
        "env/Lib/vendored.py": vendored,
        "app/venv3/pyvenv.cfg": "home = /usr/bin\n",  # nested, under a name no dot or fixed list names
        "app/venv3/bin/vendored.py": vendored,
        "lib/python3.11/site-packages/dep.py": vendored,  # no pyvenv.cfg here: the name is enough
        "site-packages/dep.py": vendored,
    }))
    assert [(problem.module, problem.line) for problem in found.problems] == [
        ("looks_like_env.client_code", 1),
        ("tools", 1),
    ]


def test_production_scan_clears_agentogami() -> None:
    assert scan_tree(Path(agentogami.__file__).parent) == []


def test_production_scan_matches_the_seams_scan(tmp_path: Path) -> None:
    """The production `scan_file` is T01.17's in the same words, with more calls found: over the seams' own
    sources it answers exactly as the seams' `scan_file` does, so a change to one is seen in the other."""
    sources = [
        *((f"finds {name}", source) for name, (source, _) in seams.SCAN_FINDS.items()),
        *((f"passes {name}", source) for name, source in seams.SCAN_PASSES.items()),
        *((f"planted {name}", textwrap.dedent(source)) for name, (source, _) in seams.PLANTED.items()),
    ]
    path = tmp_path / "agentogami" / "module.py"
    path.parent.mkdir()
    for label, source in sources:
        path.write_text(source, encoding="utf-8")
        said = seams.scan_file(path, tmp_path)
        assert scan_file(path, tmp_path) == said, label
        assert bool(said) is (not label.startswith("passes ")), label  # the sources do find, and do pass
