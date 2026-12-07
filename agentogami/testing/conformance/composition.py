"""The client's composition, for the conformance suite (work item 02.48; see the package docstring).

- `load_client(root, env)`: the client's `agent.yaml` and `deploy/<env>.yaml`, read with compose's loaders
  (`load_agent_spec`, `load_deploy`), as `agentogami check` reads them; the host's own loader
  (`agentogami.hosts.client`, 02.42), re-exported here.
- `migrate(schema)`: the kernel's migrations (`state.migrate.upgrade`) on a test schema, to head.
- `assembled(client, schema)`: the client's agent, built as a host builds it: `Composer.register` then
  `Composer.assemble`, on `schema`. Only the Composer's own ports differ from a host's, and nothing in
  `Composer` changes for them:
  - `secrets` is `PlaceholderSecrets`: every reference resolves to a placeholder that names it, and the
    environment is never read, so no `AGENTOGAMI_SECRET_*` value reaches the suite;
  - `http_client` sends to the census transport (`testing.census.models.CensusTransport`) with no reply: any
    model request would be recorded and refused there, so no provider and no network is reached. Assembling
    sends none (`composition.census.requests` stays empty);
  - the `Budget`'s run fence finds no run (`NotFound`), and the ceiling is the zero scope: no tool, every limit
    0. At the composition level no run is admitted. The run-level cases (A1-A7, I13) bring runtime's run
    fence, policy's ceiling and a scripted census when each ID's closing item moves its check here (see the
    package docstring).
- `dispatch_route_problems(engine, bindings)`: A2's composition part (02.76), the seed's A2 case: every toolset
  behind the kernel's own dispatch guard, every tool in it, of every toolset kind, with its `ToolSpec`; whatever it
  cannot match to ToolSpecs before a run is named (it fails closed).

Pattern from hermes-agent@0a374d167 hermes_cli/plugin_dev.py:_doctor_runtime (L28-125: the target is loaded
through the real runtime, with the network out of reach and the global state put back), with changes: the
client's agent is built by the real `Composer` on a test schema, and the network is out of reach because the
only transport the models have answers nothing, not because sockets are patched (a client's evals stay free to
use them). The resolver and the census client follow agentogami's own tests/kernel/compose/compose_harness.py
(`DictSecrets`; the census transport as `http_client`).
"""

from __future__ import annotations

import warnings
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

import httpx
from pydantic.json_schema import PydanticJsonSchemaWarning
from pydantic_ai import RunContext, Tool
from pydantic_ai.agent import _AgentFunctionToolset  # exact pinned SDK-owned empty surface (1.107.1)
from pydantic_ai.usage import RunUsage
from pydantic_ai.capabilities import ToolSearch
from pydantic_ai.toolsets import (
    AbstractToolset,
    CombinedToolset,
    FilteredToolset,
    FunctionToolset,
    IncludeReturnSchemasToolset,
    PreparedToolset,
    SetMetadataToolset,
    WrapperToolset,
)

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import (
    AgentSpec,
    AssembledAgent,
    Limits,
    NotFound,
    RunScope,
    Secret,
    SecretRef,
    SpecRef,
    ToolSpec,
)
from agentogami.hosts.client import ClientFiles, load_client
from agentogami.kernel.budget import Budget
from agentogami.kernel.compose import Composer
from agentogami.kernel.compose.construction import _capabilities, _label, _own  # compose's own walk of a composition
from agentogami.kernel.compose.tools import Binding
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability
from agentogami.kernel.dispatch.guard import _function_name_matches
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async

if TYPE_CHECKING:
    from pydantic_ai import Agent

    from agentogami.testing.db import PgSchema

__all__ = [
    "CLIENT_ID",
    "PLACEHOLDER",
    "ClientComposition",
    "ClientFiles",
    "PlaceholderSecrets",
    "assembled",
    "dispatch_route_problems",
    "dispatch_route_problems_async",
    "load_client",
    "migrate",
]

CLIENT_ID = "conformance"
"""The client the suite's composer writes its spec snapshot for, in the run's own schema."""
PLACEHOLDER = "conformance-placeholder-"
"""Every secret resolves to this followed by the reference's name: never a real value."""
# The zero scope's deadline: any aware datetime will do, since nothing is admitted under it.
_DEADLINE = datetime(2000, 1, 1, tzinfo=timezone.utc)


@contextmanager
def _private_schema_warnings() -> Iterator[None]:
    """Schema warnings quote private defaults; retain schema errors and other warnings (04.05)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PydanticJsonSchemaWarning)
        yield



# values), with a placeholder for every reference instead of a dict.
class PlaceholderSecrets:
    """A `SecretResolver` that never reads the environment: each reference resolves to a placeholder naming it."""

    async def resolve(self, ref: SecretRef) -> Secret:
        return Secret(f"{PLACEHOLDER}{ref.secret}")


@dataclass(frozen=True)
class ClientComposition:
    """The client's agent as the suite assembled it, and what it was built with."""

    client: ClientFiles
    bindings: tuple[ToolSpec, ...]  # Composer's complete authority, never another module/build walk
    capability_of: Mapping[str, str]
    composer: Composer
    spec_ref: SpecRef
    agent: AssembledAgent
    census: CensusTransport
    secrets: PlaceholderSecrets

    @property
    def engine(self) -> Any:
        """The assembled PydanticAI agent."""
        return self.agent.engine


def dispatch_route_problems(engine: Agent[Any, Any], bindings: Iterable[Binding | ToolSpec]) -> list[str]:
    """Synchronous conformance entry point; async callers await the sibling seam."""
    return run_async(dispatch_route_problems_async(engine, bindings))


async def dispatch_route_problems_async(engine: Agent[Any, Any], bindings: Iterable[Binding | ToolSpec]) -> list[str]:
    """A2's composition part, in words; `[]` is clean (work items 02.48 and 02.76). Each toolset of `engine` is behind
    the kernel's own dispatch guard (a `GuardToolset` on the kernel capability's ledger, not the run-level guard), or
    it is the SDK's own function toolset, empty. Behind the guard, every tool is listed by the name the model sees,
    through the wrappers that keep names and plain combined toolsets (`_KEEPS_NAMES`), down to plain function
    toolsets, which carry compose's native tools, the legacy adapter's and a capability's alike; and each has a
    `ToolSpec` in dispatch's registry, a declared tool (`bindings`) its own.

    It fails closed: whatever it cannot match to ToolSpecs before a run is named, never passed. That is any other
    toolset kind, a subclass of a walked one included: a wrapper that may rename or add tools (a prefix, a rename, a
    client's own), and a toolset whose tools cannot be listed before a run (an MCP server's, an external one, a
    dynamic one), until its connector item lists them; a function tool that may rename itself; and a capability
    other than the kernel's that adds a toolset to each run (`get_wrapper_toolset`), except the SDK's own
    `ToolSearch` (`_PER_RUN_EXEMPT`)."""
    kernels = [cap for cap in engine.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
    if len(kernels) != 1:
        return [f"the engine has {len(kernels)} kernel tool capabilities; it must have one"]
    kernel = kernels[0]

    problems: list[str] = []
    exposed: list[str] = []
    for toolset in engine.toolsets:
        if (type(toolset) is FunctionToolset or
                (type(toolset) is _AgentFunctionToolset and toolset is engine._function_toolset)) and not toolset.tools:
            continue  # the SDK's own function toolset, which compose leaves empty
        if isinstance(toolset, GuardToolset) and toolset.ledger is kernel.ledger and not toolset.run_level:
            # Composition visibility is independent of a run's granted scope.
            # As in reference.harness's direct guard probe, no run is admitted,
            # no body/model is invoked and no deps grant is supplied here.
            ctx = RunContext(deps=None, model=engine.model, usage=RunUsage())
            names, unmatched = await _listed(toolset, ctx)
            exposed += names
            problems += unmatched
        else:
            problems.append(f"{_label(toolset)} is outside the kernel's own dispatch guard (G15)")
    problems += [
        f"{type(cap).__name__} adds a toolset to each run (get_wrapper_toolset): its tools cannot be matched to"
        " ToolSpecs before a run"
        for cap in _capabilities(engine.root_capability)
        if cap is not kernel and type(cap) not in _PER_RUN_EXEMPT and _own(cap, "get_wrapper_toolset")
    ]

    problems += [f"{name} has no ToolSpec in dispatch's registry" for name in exposed if kernel.registry.resolve(name) is None]
    # The kernel's completed authority includes module, artifact and capability
    # declarations. A caller's partial/empty legacy bindings cannot drop them.
    declarations = list(kernel.registry.specs)
    declarations.extend(binding if isinstance(binding, ToolSpec) else binding.spec for binding in bindings)
    checked: set[str] = set()
    for declaration in declarations:
        name = declaration.name
        if name in checked and kernel.registry.resolve(name) == declaration:
            continue
        checked.add(name)
        mcp = kernel._mcp_tools.get(name)
        if mcp is not None and mcp._allow[mcp._remote_name(name)].expose is False:
            continue  # reviewed hidden READs are callable only by governed lookup
        if name not in exposed:
            problems.append(f"{name} is declared, but no toolset behind the dispatch guard has it")
        elif kernel.registry.resolve(name) != declaration:
            problems.append(f"{name} is declared, but dispatch's registry has another ToolSpec for it")
    return problems


# The wrappers the walk descends through, by exact type (a subclass may override `get_tools`): each keeps the names
# of the tools it wraps and adds none (pydantic_ai 1.107.1):
# - composition `GuardToolset` hands names through; the run-level guard also validates final definitions;
# - `WrapperToolset` hands its `get_tools` on (toolsets/wrapper.py:60-61);
# - `FilteredToolset` keeps a subset of them, by name (toolsets/filtered.py:24-32);
# - `PreparedToolset` raises when its prepare function adds or renames a tool; its final shapes are checked too;
#   `SetMetadataToolset` and `IncludeReturnSchemasToolset` keep its `get_tools` (set_metadata.py:13,
#   include_return_schemas.py:12). `DeferredLoadingToolset` keeps it too, but hides tools behind `ToolSearch`'s
#   added tool (G8), so it is named.
# A plain `CombinedToolset` is their union, and refuses two tools of one name (toolsets/combined.py:66-88); a plain
# `FunctionToolset`, the leaf, lists its tools by their names, unless a tool's `prepare` renames it (tools.py:665-669).
_KEEPS_NAMES: tuple[type[AbstractToolset[Any]], ...] = (
    GuardToolset,
    WrapperToolset,
    FilteredToolset,
    PreparedToolset,
    SetMetadataToolset,
    IncludeReturnSchemasToolset,
)
# The one capability besides the kernel's that may add a toolset to each run: the SDK's `ToolSearch`, auto-injected
# into every agent (agent/__init__.py:2924-2927), by exact type. Its toolset (capabilities/_tool_search.py:186-210)
# keeps every name it wraps and adds only the SDK's own `search_tools`, and only when a tool is deferred
# (toolsets/_tool_search.py:284-345: L295-296 hand the tools on as they are, L298-301 refuse a tool of that name),
# which compose refuses (G8).
_PER_RUN_EXEMPT: tuple[type[Any], ...] = (ToolSearch,)
_MAY_RENAME = "may rename or add tools: its tools cannot be matched to ToolSpecs before a run"


# Pattern from hermes-agent@0a374d167 tools/registry.py:ToolRegistry.register (L697-730: a tool that would shadow
# another toolset's is rejected, not let through), with changes: the walk names, in words, every toolset kind it
# cannot match to ToolSpecs, instead of rejecting a registration.
async def _listed(toolset: AbstractToolset[Any], ctx: RunContext[Any]) -> tuple[list[str], list[str]]:
    """Read the SDK's filtered surface only after the exact-type conservative walk.

    Preparation may safely change descriptions or hide tools. Names and dispatch
    shapes still have to match; unsupported wrappers are never executed here.
    """
    names, problems = _readable(toolset)
    if problems:
        # Keep the known siblings visible when one branch is unsupported.
        return names, problems
    try:
        async with toolset:
            tools = await toolset.get_tools(ctx)
    except Exception:
        return [], ["tool preparation cannot be matched to ToolSpecs before a run"]
    names: list[str] = []
    for name, tool in tools.items():
        definition = tool.tool_def
        if not _function_name_matches(name, tool):
            original = next((key for key, candidate in tool.toolset.tools.items()
                             if candidate.function_schema.validator is tool.args_validator), name)
            problems.append(f"tool {original} may rename itself (a prepare function or a Tool subclass): it cannot be matched to a ToolSpec"
                            " before a run")
        elif (definition.name != name or definition.kind != "function" or definition.defer_loading
              or definition.with_native is not None or definition.unless_native is not None
              or definition.tool_kind is not None or definition.outer_typed_dict_key is not None):
            problems.append("unsupported prepared tool definition (G4/G8/G15)")
        else:
            names.append(name)
    return names, problems


def _readable(toolset: AbstractToolset[Any]) -> tuple[list[str], list[str]]:
    """Preflight only: never invoke an unsupported toolset or subclass."""
    kind = type(toolset)
    from agentogami.adapters.mcp import PinnedToolset
    if kind is PinnedToolset:
        return [], []  # final names/definitions are discovered and pinned by _listed
    if kind in _KEEPS_NAMES:
        return _readable(toolset.wrapped)  # type: ignore[attr-defined]
    if kind is CombinedToolset:
        names: list[str] = []
        problems: list[str] = []
        for child in toolset.toolsets:  # type: ignore[attr-defined]
            child_names, child_problems = _readable(child)
            names += child_names
            problems += child_problems
        return names, problems
    from agentogami.capabilities.retrieval.http import HttpRetrievalToolset
    from agentogami.capabilities.web.http import WebToolset  # W8: the brain composes web; plain Tools behind an owned client
    if kind in (FunctionToolset, HttpRetrievalToolset, WebToolset):
        tools = toolset.tools  # type: ignore[attr-defined]
        return list(tools), [
            f"tool {name} may rename itself (a prepare function or a Tool subclass): it cannot be matched to a ToolSpec"
            " before a run"
            for name, tool in tools.items()
            if type(tool) is not Tool
        ]
    if isinstance(toolset, WrapperToolset):
        return [], [f"{kind.__name__} {_MAY_RENAME}"]
    return [], [f"{kind.__name__} is behind the dispatch guard, but its tools cannot be listed before a run"]


def migrate(schema: PgSchema) -> None:
    """The kernel's migrations on `schema`, to head (as `agentogami.kernel.state.migrate.upgrade` runs them)."""

    async def go() -> None:
        engine = schema.engine()
        try:
            await upgrade(engine, contract=True)
        finally:
            await engine.dispose()

    run_async(go())


@contextmanager
def assembled(client: ClientFiles, schema: PgSchema, *, _native_catalog: bool = False, _research=None) -> Iterator[ClientComposition]:
    """Preserve caller-bound hosts unless shipped native catalog certification is explicit."""
    if _native_catalog:
        from agentogami.testing.fakes.native_capabilities import native_fixture_bindings
        bindings = native_fixture_bindings(client, CATALOG)
    else:
        bindings = nullcontext()
    with bindings:
        with _assembled(client, schema, _research=_research) as made:
            yield made


@contextmanager
def _assembled(client: ClientFiles, schema: PgSchema, *, _research=None) -> Iterator[ClientComposition]:
    """The client's agent, registered and assembled on `schema`, which must be migrated (see the module
    docstring). Raises compose's `SpecRejected` when the spec is refused."""
    census = CensusTransport("anthropic", ())  # no reply: the wire only shapes replies, and none is sent
    http = httpx.AsyncClient(transport=census)
    engine = schema.engine()
    secrets = PlaceholderSecrets()
    from agentogami.hosts.tasks import TaskPreflight, task_tables
    from agentogami.hosts.triggers import TriggerPreflight
    from agentogami.hosts.trigger_schema import trigger_tables
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, task_artifact_names
    from agentogami.hosts.verification import VerificationService
    from agentogami.hosts.verification_schema import verification_tables
    from agentogami.hosts.quality import QualityHost
    from agentogami.hosts.quality_schema import quality_tables
    from agentogami.hosts.product import ProductServices
    from agentogami.adapters.artifacts import FilesystemArtifactStore
    artifact_dir = TemporaryDirectory(prefix="agentogami-composition-")
    units = SqlUnitOfWorkFactory(engine)
    artifacts = FilesystemArtifactStore(Path(artifact_dir.name), client_id=CLIENT_ID,
                                       referenced=task_artifact_names(units, CLIENT_ID))
    budget = Budget(emit=emit, fence=_no_run)
    research = None
    if ("delegation" in client.spec.capabilities
            or client.spec.capabilities.get("deep_search", {}).get("allowed_specs")):
        from agentogami.hosts.delegation import _ResearchPlan
        research = _ResearchPlan(CLIENT_ID, client.spec, _research, client.deploy)
    elif _research is not None:
        raise ValueError("research inputs require enabled delegation")
    local_retrieval, knowledge = _knowledge_binding(client, engine, units, artifacts)
    composer = Composer(
        client_id=CLIENT_ID,
        deploy=client.deploy,
        units=units,
        budget=budget,
        capability_tables={"tasks": task_tables(), "trg": trigger_tables(), "ver": verification_tables(),
                           "quality": quality_tables()},
        # The real publication binding retains the same no-run fence as every
        # other host here. Assembly grants neither a run nor publication rights.
        _quality=(QualityHost(ProductServices(Path(artifact_dir.name) / "workspaces"),
            units=units, fence=_no_run, authority=None, clock=lambda: datetime.now(timezone.utc))
            if "quality" in client.spec.capabilities else None),
        _triggers=TriggerPreflight(units=units, fence=_no_run, authority=None),
        # 05.38: the production builder's own ingestion service; its ports are rebound by the fixture's setup.
        _retrieval=local_retrieval,
        _knowledge=knowledge,
        _verification=(VerificationService(units=units,fence=_no_run,authority=None,artifacts=artifacts)
                       if 'ver' in client.spec.capabilities else None),
        _tasks=TaskPreflight(units=units, budget=budget, fence=_no_run, authority=None),
        _task_artifacts=GuardedTaskArtifacts(artifacts, units=units, fence=_no_run),
        fence=_no_run,  # supplies MCP admission; this composition still admits no run
        secrets=secrets,
        ceiling=_zero_ceiling,
        http_client=http,
        catalog=CATALOG,
        client_root=client.root,
        act_requirements=_host_act_requirements(client.spec),
        # the composer passes (ref, spec); the plan's binding is looked up at each call (a test may replace it)
        _delegate_for=None if research is None else (lambda ref, spec=None: research.tool_for(ref)),
        _deep_search_for=None if research is None else research.search_for,
        _web_child_refs=() if research is None else research.web_child_refs,
    )

    async def build() -> tuple[SpecRef, AssembledAgent]:
        if research is not None:
            for expected, child in research.inputs.specs.items():
                assert await composer.register(child) == expected
                await composer.assemble(expected)
        spec_ref = await composer.register(client.spec)
        return spec_ref, await composer.assemble(spec_ref)

    async def close() -> None:
        await http.aclose()
        await engine.dispose()

    try:
        with _private_schema_warnings():
            spec_ref, agent = run_async(build())
            declarations, capability_of = composer._assembled_tools(spec_ref, engine=agent.engine)
        yield ClientComposition(
            client=client,
            bindings=declarations,
            capability_of=capability_of,
            composer=composer,
            spec_ref=spec_ref,
            agent=agent,
            census=census,
            secrets=secrets,
        )
    finally:
        run_async(close())
        artifact_dir.cleanup()


def _knowledge_binding(client, engine, units, artifacts):
    from types import SimpleNamespace
    from agentogami.hosts.knowledge_wiring import build_knowledge_host
    host = SimpleNamespace(engine=engine, units=units, artifacts=artifacts)
    return build_knowledge_host(host, client.spec, client.deploy, fence=_no_run, authority=None, fetcher=None)


def _host_act_requirements(spec):
    from agentogami.hosts.requirements import profile_requirements
    return profile_requirements(spec.profile)


async def _no_run(uow: Any, fence: Any) -> Any:
    """The `Budget`'s run fence at the composition level: there is no run, so none is found."""
    raise NotFound("the conformance composition admits no run")


async def _zero_ceiling(spec: AgentSpec) -> RunScope:
    """The ceiling port at the composition level: the zero scope, no tool and every limit 0."""
    return RunScope(
        allowed_tools=frozenset(),
        limits=Limits(model_requests=0, tool_calls=0, active_time_s=0.0, policy_denials=0, spend=0),
        depth=0,
        deadline=_DEADLINE,
    )
