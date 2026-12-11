"""T02.90: compose, the only builder of kernel agents (compose-context.md section 4, section 5 row 02.90,
section 6 T02.90; design section 4.1 L225, L238-239, section 4.3 L311, section 4.6 L363-367, I1 L522;
spec 01 App. A.2 G1-G15).

- T02.90 `test_kernel_capability_first`: the assembled agent passes the seams' `check_composition`; the
  kernel capability is the first top-level capability by identity and the model guard the last; a
  client capability that asks to be outermost cannot move it, and one that claims to wrap every
  capability makes a cycle, which compose refuses.
- T02.90 `test_toolsets_guarded`: every toolset reaching the agent is a dispatch guard of the kernel's
  ledger, outermost; the only other one is the SDK's own function toolset, which compose leaves empty.
- T02.90 `test_snapshot_once_per_hash`: the same spec registered twice writes one row (not even an
  update); an edited prompt file is a new hash and a new row.
- The assist example runs end to end on the census transport, on both wires: one reservation per
  request, every request carries its attempt ID, and the tool ran through dispatch.
- A native tool's body gets the client's deps, never the run's `RunDeps`.
- Refused outright: `mcp:`, `capabilities:` and `skills:` entries, a role on a provider or model the
  deploy file does not list, a `Hooks` capability, an `ExternalToolset` or a dynamic toolset or
  capability reaching the build (a bare function, the SDK's own class, or a subclass of it), and a
  snapshot that no longer matches its hash.
- The agent: `instrument=False`, `end_strategy='early'`, `RunDeps` deps, `DeferredToolRequests` among
  the output types, every model governed.
- The deploy file is the composer's, given at construction (one deployment per process), and the
  provider's `unbilled_errors_source` reaches every `ProviderModel` compose builds; a provider
  on an Ollama server sends no window (02.57; Ollama's OpenAI-compatible endpoint ignores `num_ctx`).
- A model's `reasoning_echo` opt-in reaches its own `ProviderModel`, the role's and each fallback's (02.57b).
- The package versions the snapshot and the assembled agent carry are read once, at import.
- A secret value never reaches the snapshot, the report, the assembled agent's repr, an error or a
  request body (only the auth header).

Postgres tests use `compose_db` (a migrated schema of its own); the rest run with no database, or on a
unit-of-work factory nobody listens on, so a register that reached the database would raise
`StateUnavailable` instead of the refusal the test expects.
"""

from __future__ import annotations

import gc
import json
import weakref
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any

import compose_probe_tools
import httpx
import pytest
import yaml
from compose_harness import (
    AGENT_YAML,
    CLIENT_ID,
    DEV_YAML,
    FAKE_KEY,
    BudgetDb,
    DictSecrets,
    RecordingEmit,
    SeededRun,
    ToolCallCensus,
    ToolUse,
    composer,
    dev_secrets,
    fixed_ceiling,
    make_budget,
    run_deps,
)
from pydantic_ai import Agent
from pydantic_ai.capabilities import (
    AbstractCapability,
    CapabilityOrdering,
    CombinedCapability,
    DynamicCapability,
    Hooks,
    WrapperCapability,
)
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolReturnPart
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.toolsets import AbstractToolset, ExternalToolset, FunctionToolset, WrapperToolset
from pydantic_ai.toolsets._dynamic import DynamicToolset  # spec 01 App. A: the SDK's private module
from pydantic_ai.usage import RequestUsage, UsageLimits
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import (
    AgentSpec,
    AssembledAgent,
    EffectClass,
    GovernanceBypass,
    OperationStatus,
    PreparedAction,
    RunDeps,
    RunFence,
    Secret,
    SecretUnavailable,
    SpecRef,
    SpecRejected,
)
from agentogami.kernel.compose import Composer, DeploySpec, build_engine, load_agent_spec, load_deploy, spec_hash
from agentogami.kernel.compose import composer as composer_module
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability, ToolRegistry, sdk_tool
from agentogami.kernel.dispatch.operation_rows import insert_operation
from agentogami.kernel.gateway import GovernedModel, ModelGuard, ProviderModel, build_model
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine, run_async
from agentogami.testing.census.models import Text
from agentogami.testing.census.tools import Minted, Redeemed, ToolCensus
from agentogami.testing.seams.construction import check_composition

UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"
LIMITS = UsageLimits(count_tokens_before_request=False)
"""What runtime (02.32) passes at `iter()`: the agent constructor takes no usage limits."""
PROMPT = "How many words are in: the quick brown fox"


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------


def _tree(cap: AbstractCapability[Any]) -> Iterator[AbstractCapability[Any]]:
    yield cap
    if isinstance(cap, CombinedCapability):
        for child in cap.capabilities:
            yield from _tree(child)
    if isinstance(cap, WrapperCapability):
        yield from _tree(cap.wrapped)


def _parts(agent: Agent[Any, Any]) -> tuple[KernelToolCapability, ModelGuard]:
    """The one kernel capability and the one model guard anywhere in the agent's capability tree,
    found by type, so the order checks below compare identities and never assume them."""
    found = list(_tree(agent.root_capability))
    kernels = [cap for cap in found if isinstance(cap, KernelToolCapability)]
    guards = [cap for cap in found if isinstance(cap, ModelGuard)]
    assert len(kernels) == 1 and len(guards) == 1, [type(cap).__name__ for cap in found]
    return kernels[0], guards[0]


def _tool_names(toolset: AbstractToolset[Any]) -> set[str]:
    if isinstance(toolset, WrapperToolset):
        return _tool_names(toolset.wrapped)
    if isinstance(toolset, FunctionToolset):
        return set(toolset.tools)
    raise AssertionError(f"unexpected toolset {type(toolset).__name__}")


def _assemble(
    db: BudgetDb, spec: AgentSpec | None = None, deploy: DeploySpec | None = None, **ports: Any
) -> tuple[SpecRef, AssembledAgent]:
    """Register `spec` (the assist example by default) on a composer of `deploy` (its dev file), then
    assemble it."""

    async def go(engine: AsyncEngine) -> tuple[SpecRef, AssembledAgent]:
        made = composer(SqlUnitOfWorkFactory(engine), deploy=deploy, **ports)
        ref = await made.register(spec or load_agent_spec(AGENT_YAML))
        return ref, await made.assemble(ref)

    return db.run(go)


def _offline(fn: Callable[[SqlUnitOfWorkFactory], Awaitable[Any]]) -> Any:
    """`fn(units)` on a factory whose database nobody listens on (see the module docstring)."""

    async def go() -> Any:
        engine = make_engine(UNREACHABLE, pooled=False)
        try:
            return await fn(SqlUnitOfWorkFactory(engine))
        finally:
            await engine.dispose()

    return run_async(go())


def _register_offline(spec: AgentSpec, deploy: DeploySpec | None = None) -> Any:
    return _offline(lambda units: composer(units, deploy=deploy).register(spec))


def _example(**changes: Any) -> AgentSpec:
    """The assist example with `changes` to its top-level keys."""
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(changes)
    return AgentSpec.model_validate(raw)


def _refusals(error: pytest.ExceptionInfo[SpecRejected]) -> str:
    """The refusals of the error, as text: `validate`'s are records (rule, where, message, hint), the
    others (a snapshot, an engine) are strings."""
    return " | ".join(
        item if isinstance(item, str) else f"{item['rule']}: {item['where']}: {item['message']}"
        for item in error.value.report["refusals"]  # type: ignore[index]
    )


async def _snapshots(engine: AsyncEngine, digest: str) -> list[dict[str, Any]]:
    """The snapshot rows of `digest`, with `xmin`: an UPDATE changes it, so an equal `xmin` is an
    untouched row."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT xmin::text AS xmin, client_id, tenant_id, spec_hash, spec, report, core_release, created_at "
                "FROM spec_snapshots WHERE client_id = :c AND spec_hash = :h"
            ),
            {"c": CLIENT_ID, "h": digest},
        )
        return [dict(row._mapping) for row in rows]


def _on_wire(deploy: DeploySpec, wire: str) -> DeploySpec:
    """The dev file with its provider on `wire` (the provider keeps its name, so the example's role
    `anthropic:claude-sonnet-4-6` still resolves; only the wire and its base URL change)."""
    raw = deploy.model_dump(mode="json")
    if wire == "openai":
        raw["providers"]["anthropic"].update(wire="openai", base_url="https://api.openai.com/v1")
    return DeploySpec.model_validate(raw)


def _governed(units: SqlUnitOfWorkFactory) -> GovernedModel:
    """A governed model `build_model` made, for the build checks that never send a request."""
    prices = Prices(currency="USD", input=400_000, output=2_000_000, cache_read=40_000, cache_write=800_000)
    return build_model(
        "main",
        ProviderModel(wire="anthropic", base_url="https://api.anthropic.com", model_name="claude-sonnet-4-6",
                      api_key=Secret(FAKE_KEY), max_output_tokens=1000),
        budget=make_budget(RecordingEmit()),
        units=units,
        bound=request_bound(prices, 1000),
        cost=usage_cost(prices),
    )


# --------------------------------------------------------------------------------------------
# T02.90
# --------------------------------------------------------------------------------------------


class _Outermost(AbstractCapability[Any]):
    """A client capability that asks to be outermost, as the SDK's own outermost ones do."""

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost")


class _Rival(AbstractCapability[Any]):
    """A capability that claims to wrap every other one, as the kernel capability does."""

    def get_ordering(self) -> CapabilityOrdering:
        return CapabilityOrdering(position="outermost", wraps=(AbstractCapability,))


@pytest.mark.postgres
def test_kernel_capability_first(compose_db: BudgetDb, example_tools: None) -> None:
    _, assembled = _assemble(compose_db)
    agent = assembled.engine
    assert isinstance(agent, Agent)
    kernel, guard = _parts(agent)
    assert check_composition(agent, kernel, model_guard=guard) == []
    top = list(agent.root_capability.capabilities)
    assert top[0] is kernel and top[-1] is guard

    async def rebuild(units: SqlUnitOfWorkFactory) -> None:
        model = _governed(units)
        # A client capability asking to go first: the kernel stays first.
        fresh = KernelToolCapability(ToolRegistry())
        pushed = build_engine(name="pushed", model=model, kernel=fresh, capabilities=[_Outermost()], instructions="x")
        pushed_kernel, pushed_guard = _parts(pushed)
        assert pushed_kernel is fresh
        assert list(pushed.root_capability.capabilities)[0] is fresh
        assert check_composition(pushed, fresh, model_guard=pushed_guard) == []
        # One that claims to wrap everything too: a cycle, refused.
        with pytest.raises(SpecRejected) as refused:
            build_engine(name="rival", model=model, kernel=KernelToolCapability(ToolRegistry()),
                         capabilities=[_Rival()], instructions="x")
        assert "order" in _refusals(refused)

    _offline(rebuild)


@pytest.mark.postgres
def test_toolsets_guarded(compose_db: BudgetDb, example_tools: None) -> None:
    _, assembled = _assemble(compose_db)
    agent = assembled.engine
    kernel, _ = _parts(agent)
    ledger = kernel.guard(FunctionToolset()).ledger  # the kernel's ledger, through its public guard
    guarded: set[str] = set()
    for toolset in agent.toolsets:
        if isinstance(toolset, GuardToolset):
            assert toolset.ledger is ledger, "a guard of another ledger"
            guarded |= _tool_names(toolset.wrapped)
        else:
            # The SDK's own function toolset (`Agent(tools=...)`), which compose never fills.
            assert type(toolset).__name__ == "_AgentFunctionToolset", type(toolset).__name__
            assert not toolset.tools, f"tools outside a guard: {sorted(toolset.tools)}"  # type: ignore[attr-defined]
    assert guarded == {"text.word_count"}


@pytest.mark.postgres
def test_snapshot_once_per_hash(compose_db: BudgetDb, example_tools: None, tmp_path: Path) -> None:
    prompt = tmp_path / "prompts" / "system.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_bytes(b"You count words. Call text.word_count and report the number it returns.")
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))
    raw.update(name="snapshot-probe", instructions="prompts/system.md")
    path = tmp_path / "agent.yaml"
    path.write_bytes(yaml.safe_dump(raw).encode("utf-8"))

    async def go(engine: AsyncEngine) -> tuple[Any, ...]:
        made = composer(SqlUnitOfWorkFactory(engine))
        first = await made.register(load_agent_spec(path))
        before = await _snapshots(engine, first.spec_hash)
        second = await made.register(load_agent_spec(path))  # the same spec, loaded again
        after = await _snapshots(engine, first.spec_hash)
        prompt.write_bytes(b"You are a terse assistant.")
        edited = await made.register(load_agent_spec(path))
        return first, second, before, after, edited, await _snapshots(engine, edited.spec_hash)

    first, second, before, after, edited, edited_rows = compose_db.run(go)
    assert second == first
    assert len(before) == 1 and after == before, "the second register wrote to the row"
    [row] = before
    assert (row["client_id"], row["tenant_id"], row["spec_hash"]) == (CLIENT_ID, "*", first.spec_hash)
    assert row["spec"]["instructions"] == "You count words. Call text.word_count and report the number it returns."
    assert row["report"] == {
        "profile": "assist",
        "roles": {"main": "anthropic:claude-sonnet-4-6"},
        "tools": [{"name": "text.word_count", "version": "1", "effect": EffectClass.READ.value}],
        "refusals": [],
    }
    assert row["core_release"] == version("agentogami")
    assert first == SpecRef(client_id=CLIENT_ID, name="snapshot-probe", version="0.1.0", spec_hash=first.spec_hash)
    assert edited.spec_hash != first.spec_hash
    assert len(edited_rows) == 1 and edited_rows[0]["spec"]["instructions"] == "You are a terse assistant."


# --------------------------------------------------------------------------------------------
# The example, end to end
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("wire", ["anthropic", "openai"])
def test_assist_example_runs_end_to_end_on_the_census(compose_db: BudgetDb, example_tools: None, wire: str) -> None:
    """The fake model calls `text.word_count`, then answers. Runtime (02.32) is not built, so the run
    is the SDK's `run()` with `RunDeps` built by hand and the usage limits runtime will pass."""
    run = compose_db.seed_run()
    census = ToolCallCensus(wire, [ToolUse("text.word_count", {"text": "the quick brown fox"}), Text("It has 4 words.")])  # type: ignore[arg-type]
    tools = ToolCensus()
    spec = load_agent_spec(AGENT_YAML)

    async def go(engine: AsyncEngine) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine), deploy=_on_wire(load_deploy(DEV_YAML), wire),
                        http_client=httpx.AsyncClient(transport=census), observer=tools)
        assembled = await made.assemble(await made.register(spec))
        return await assembled.engine.run(PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)

    result = compose_db.run(go)
    assert result.output == "It has 4 words."

    # One reservation per request, matched one to one by the attempt ID each request carried.
    reservations = compose_db.reservations(run)
    assert len(census.requests) == 2 and len(reservations) == 2
    assert census.check(row["attempt_id"] for row in reservations) == []
    # Each settled at the deploy file's prices (100 input at 0.4, 20 output at 2.0 micro-units a
    # token), under the bound it held (a settled reservation holds nothing more: `held` is 0).
    assert [(row["status"], row["actual"], row["held"]) for row in reservations] == [("settled", 80, 0), ("settled", 80, 0)]
    assert all(row["bound"] >= row["actual"] for row in reservations)

    # The tool ran through dispatch: a token minted and redeemed for its call, and its result returned.
    assert [event.tool_name for event in tools.of(Minted)] == ["text.word_count"]
    assert {event.tool_name for event in tools.of(Redeemed)} == {"text.word_count"}
    assert tools.check(result.all_messages()) == []
    returns = [
        part.content for message in result.all_messages() if isinstance(message, ModelRequest)
        for part in message.parts if isinstance(part, ToolReturnPart)
    ]
    assert returns == ["4 words"]

    # The spec's instructions pass through as its text, and the tool reaches the model by its name.
    first = census.requests[0].body.decode("utf-8")
    assert spec.instructions in first and "text.word_count" in first


@pytest.mark.postgres
def test_ollama_deploy_sends_no_num_ctx(compose_db: BudgetDb, example_tools: None) -> None:
    """A provider the deploy file says is an Ollama server (`server: ollama`) sends its model's `window` nowhere: compose
    still hands the provider's `server` and the model's `window` to `ProviderModel` (the gateway fits each request in
    that window), but Ollama's OpenAI-compatible endpoint ignores `options.num_ctx` (docs.ollama.com/api/
    openai-compatibility, "Setting the local context size"), so the request carries no `options`. The window is what
    Ollama must be set up to give the model, which `validate` warns of (`ollama-window`) and the connection test reads."""
    run = compose_db.seed_run()
    raw = _on_wire(load_deploy(DEV_YAML), "openai").model_dump(mode="json")
    raw["providers"]["anthropic"]["server"] = "ollama"
    raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]["window"] = 131_072
    census = ToolCallCensus("openai", [Text("Hello.")])

    async def go(engine: AsyncEngine) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine), deploy=DeploySpec.model_validate(raw),
                        http_client=httpx.AsyncClient(transport=census))
        assembled = await made.assemble(await made.register(load_agent_spec(AGENT_YAML)))
        return await assembled.engine.run(PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)

    assert compose_db.run(go).output == "Hello."
    [request] = census.requests
    assert "options" not in json.loads(request.body)


class _ClientServices:
    """A client's own services, which its tools read as `ctx.deps` (design section 12.2 `ctx.deps.acme`)."""

    acme = "acme-client"


@pytest.mark.postgres
def test_client_deps_reach_a_native_tool_and_run_deps_never_do(compose_db: BudgetDb) -> None:
    compose_probe_tools.SEEN.clear()
    run = compose_db.seed_run()
    client = _ClientServices()
    census = ToolCallCensus("anthropic", [ToolUse("probe.deps"), Text("done")])
    spec = _example(name="deps-probe", tools={"modules": ["compose_probe_tools"]})

    async def go(engine: AsyncEngine) -> Any:
        made = composer(SqlUnitOfWorkFactory(engine), http_client=httpx.AsyncClient(transport=census),
                        ceiling=fixed_ceiling(["probe.deps"]), client_deps=client)
        assembled = await made.assemble(await made.register(spec))
        deps = run_deps(run, assembled.ceiling, scopes=("probe.read",))
        return await assembled.engine.run(PROMPT, deps=deps, usage_limits=LIMITS)

    assert compose_db.run(go).output == "done"
    assert compose_probe_tools.SEEN == [client]
    assert not any(isinstance(seen, RunDeps) for seen in compose_probe_tools.SEEN)


@pytest.mark.postgres
def test_assembled_read_checks_stored_operations_before_its_body(compose_db: BudgetDb) -> None:
    """03.02: production composition supplies scoped lookup, even for an allowed free READ."""
    compose_probe_tools.SEEN.clear()
    run = compose_db.seed_run()
    client, tools = _ClientServices(), ToolCensus()
    census = ToolCallCensus("anthropic", [ToolUse("probe.deps"), Text("done")])
    spec = _example(name="read-replay-probe", tools={"modules": ["compose_probe_tools"]})

    async def go(engine: AsyncEngine) -> Any:
        units = SqlUnitOfWorkFactory(engine)
        prepared = PreparedAction(
            op_id="stored-compose-read", call_key=(run.run_id, "toolu_census_0"),
            tool="probe.deps", tool_version="1", effect=EffectClass.READ, args={}, resource_key=None,
            preconditions={}, description="Stored approved read", digest="0" * 64,
        )
        async with units(run.scope) as uow:
            await insert_operation(uow, prepared, status=OperationStatus.SUCCEEDED,
                                   idempotency_key=prepared.op_id, generation=run.fence.generation,
                                   admitted_at=datetime(2026, 10, 13, tzinfo=timezone.utc))
        made = composer(units, http_client=httpx.AsyncClient(transport=census), observer=tools,
                        ceiling=fixed_ceiling(["probe.deps"]), client_deps=client)
        assembled = await made.assemble(await made.register(spec))
        return await assembled.engine.run(PROMPT, deps=run_deps(run, assembled.ceiling, scopes=("probe.read",)),
                                          usage_limits=LIMITS)

    result = compose_db.run(go)
    returns = [part.content for message in result.all_messages() if isinstance(message, ModelRequest)
               for part in message.parts if isinstance(part, ToolReturnPart)]
    assert returns == ['{"error": "This call could not be authorized."}']
    assert compose_probe_tools.SEEN == [] and tools.of(Minted) == []


def test_sdk_tool_refuses_run_deps_as_client_deps() -> None:
    """The kernel's `RunDeps` (the run's tally and stop signal) never become a tool's deps."""
    run = SeededRun(run_id="run-1", segment_id="segment-1", fence=RunFence(run_id="run-1", generation=1))
    deps = run_deps(run, run_async(fixed_ceiling()(_example())))
    with pytest.raises(TypeError, match="RunDeps"):
        sdk_tool(compose_probe_tools.deps_probe, client_deps=deps)


# --------------------------------------------------------------------------------------------
# The agent compose builds
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_agent_options_and_governed_models(compose_db: BudgetDb, example_tools: None) -> None:
    secrets = dev_secrets()
    ref, assembled = _assemble(compose_db, secrets=secrets)
    agent = assembled.engine
    assert isinstance(agent, Agent)
    assert agent.instrument is False
    assert agent.end_strategy == "early"
    assert agent.deps_type is RunDeps
    assert DeferredToolRequests in agent.output_type and str in agent.output_type  # type: ignore[operator]
    assert agent.name == "assist-minimal"
    # Every model governed: the agent's is the GovernedModel the model guard was given.
    _, guard = _parts(agent)
    assert isinstance(agent.model, GovernedModel) and guard.model is agent.model
    assert (agent.model.role, agent.model.model_name) == ("main", "claude-sonnet-4-6")
    # What runtime is handed.
    assert (assembled.spec_hash, assembled.profile.value) == (ref.spec_hash, "assist")
    assert assembled.ceiling.allowed_tools == frozenset({"text.word_count"})
    assert assembled.sdk_version == version("pydantic-ai-slim")
    # The key is resolved at assemble time, never at register.
    assert secrets.resolved == ["assist-minimal/dev/anthropic"]


@pytest.mark.postgres
def test_check_refuses_an_engine_by_id_alone(compose_db: BudgetDb, example_tools: None) -> None:
    """`check` (runtime's run-start G12 check) finds the remembered entry by `id(engine)`, and must then find
    its weak reference still pointing at that very object. An entry whose reference points at another agent, or
    is dead (what an `id` reused by a later object leaves), is refused although the agent in hand is the one
    that was assembled."""

    async def go(engine: AsyncEngine) -> tuple[Composer, Agent[Any, Any]]:
        made = composer(SqlUnitOfWorkFactory(engine))
        assembled = await made.assemble(await made.register(load_agent_spec(AGENT_YAML)))
        assert isinstance(assembled.engine, Agent)
        return made, assembled.engine

    made, agent = compose_db.run(go)
    made.check(agent)  # the agent it assembled, held by identity: accepted
    entry = made._built[id(agent)]
    other = Agent()
    ghost = Agent()
    dead = weakref.ref(ghost)
    del ghost
    gc.collect()
    assert dead() is None
    for held in (weakref.ref(other), dead):
        made._built[id(agent)] = replace(entry, engine=held)
        with pytest.raises(GovernanceBypass) as refused:  # a run start that skips the governed path
            made.check(agent)
        assert "not an agent this composer assembled" in str(refused.value)


@pytest.mark.postgres
def test_unbilled_errors_source_reaches_the_provider_model(
    compose_db: BudgetDb, example_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deploy file's `providers.<name>.unbilled_errors_source` is the `ProviderModel`'s, for every
    model compose builds (two roles here); a deploy file without it gives `None`, and an error response
    then keeps its hold."""
    built: list[ProviderModel] = []
    real = composer_module.build_model

    def spy(role: str, provider: ProviderModel, **ports: Any) -> GovernedModel:
        built.append(provider)
        return real(role, provider, **ports)

    monkeypatch.setattr(composer_module, "build_model", spy)
    two_roles = _example(
        name="unbilled-probe",
        models={
            "main": {"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 1000},
            "summarizer": {"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 100},
        },
    )
    source = "the provider's price sheet of 2026-09-29: error responses are not billed"
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    raw["providers"]["anthropic"]["unbilled_errors_source"] = source
    _assemble(compose_db, two_roles, DeploySpec.model_validate(raw))
    _assemble(compose_db, two_roles)
    assert [provider.unbilled_errors_source for provider in built] == [source, source, None, None]


@pytest.mark.postgres
def test_the_evaluation_judge_never_sends_more_than_the_judge_cap_whatever_the_models_row_allows(
    compose_db: BudgetDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """review (round 16, 3): the opus row went from 8,192 to 64,000 for the agents that write files, and the judge and the critic
    (`Composer.evaluation_judge`) sent the row's own limit: USD 0.256 held per grading request. They send the row's own up to 8,192 (what every
    deployed row gave before): 64,000 -> 8,192, 4,096 -> 4,096 and 100 -> 100, the bound of each priced at that limit, and the
    provider model's own `max_output` stays the row's (the ceiling a retry may boost to; a judge asks for no retry)."""
    from agentogami.kernel.compose.composer import EVALUATION_JUDGE_MAX_OUTPUT_TOKENS, judge_output_limit
    assert EVALUATION_JUDGE_MAX_OUTPUT_TOKENS == 8_192
    assert [judge_output_limit(row) for row in (64_000, 8_193, 8_192, 4_096, 100)] == [8_192, 8_192, 8_192, 4_096, 100]
    built: dict[str, dict[str, Any]] = {}
    real = composer_module.build_model

    def spy(role: str, provider: ProviderModel, **ports: Any) -> GovernedModel:
        built[role] = {"provider": provider, **ports}
        return real(role, provider, **ports)

    monkeypatch.setattr(composer_module, "build_model", spy)
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    sonnet = raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]
    raw["providers"]["anthropic"]["models"]["big"] = {**sonnet, "max_output": 64_000, "window": 200_000}
    raw["providers"]["anthropic"]["models"]["small"] = {**sonnet, "max_output": 4_096}
    secrets = DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY})

    async def go(engine: AsyncEngine) -> None:
        made = composer(SqlUnitOfWorkFactory(engine), deploy=DeploySpec.model_validate(raw), secrets=secrets)
        for name in ("big", "small"):
            await made.evaluation_judge("anthropic", name)
            built[name] = built["judge"]

    compose_db.run(go)
    prices = Prices(**raw["providers"]["anthropic"]["models"]["big"]["prices"])
    for name, limit, row in (("big", 8_192, 64_000), ("small", 4_096, 4_096)):
        assert built[name]["provider"].max_output_tokens == limit and built[name]["provider"].max_output == row
        assert built[name]["bound"](5_000, None) == request_bound(prices, limit)(5_000, None)
    assert built["big"]["bound"](5_000, None).amount > built["small"]["bound"](5_000, None).amount


@pytest.mark.postgres
def test_every_role_gets_its_fallback_chain(
    compose_db: BudgetDb, example_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02.52: compose hands `build_model` each role's resolved fallbacks, in the spec's order, each
    on its own provider (its key resolved once per provider), with its own bound and cost from its own
    prices, so a fallback's reservation and settlement are its own model's. A role with no fallback has
    an empty chain. 02.53: each provider model carries its own model's window from the deploy file
   , the main model's and each fallback's, so the gateway fits each attempt in its own; 02.52b: and
    its own `max_output`, which a cut-off retry's boosted limit never passes."""
    built: dict[str, dict[str, Any]] = {}
    real = composer_module.build_model

    def spy(role: str, provider: ProviderModel, **ports: Any) -> GovernedModel:
        built[role] = {"provider": provider, **ports}
        return real(role, provider, **ports)

    monkeypatch.setattr(composer_module, "build_model", spy)
    cheap = {"currency": "USD", "input": 100_000, "output": 500_000, "cache_read": 10_000, "cache_write": 200_000}
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    sonnet = raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]
    raw["providers"]["anthropic"]["models"]["claude-haiku-5"] = {
        **sonnet, "prices": cheap, "window": 100_000, "max_output": 5_000,
    }
    raw["providers"]["side"] = {
        **raw["providers"]["anthropic"],
        "wire": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key": {"secret": "assist-minimal/dev/side"},
        "models": {"gpt-side": {**sonnet, "prices": {**cheap, "output": 900_000}, "window": 64_000, "max_output": 6_000}},
    }
    spec = _example(
        name="fallback-probe",
        models={
            "main": {"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 1000,
                     "fallback": ["side:gpt-side", "anthropic:claude-haiku-5"]},
            "summarizer": {"model": "anthropic:claude-haiku-5", "max_output_tokens": 100},
        },
    )
    secrets = DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY, "assist-minimal/dev/side": FAKE_KEY})
    _assemble(compose_db, spec, DeploySpec.model_validate(raw), secrets=secrets)

    main = built["main"]
    assert (main["provider"].model_name, main["provider"].window, main["provider"].max_output) == (
        "claude-sonnet-4-6", sonnet["window"], sonnet["max_output"]
    )
    assert sonnet["window"] not in (64_000, 100_000) and sonnet["max_output"] not in (5_000, 6_000)
    assert [
        (f.provider.wire, f.provider.model_name, f.provider.max_output_tokens, f.provider.window, f.provider.max_output)
        for f in main["fallbacks"]
    ] == [("openai", "gpt-side", 1000, 64_000, 6_000), ("anthropic", "claude-haiku-5", 1000, 100_000, 5_000)]
    assert built["summarizer"]["fallbacks"] == []
    assert (built["summarizer"]["provider"].window, built["summarizer"]["provider"].max_output) == (100_000, 5_000)
    assert sorted(secrets.resolved) == ["assist-minimal/dev/anthropic", "assist-minimal/dev/side"]
    # Each link's bound and cost are its own model's prices: a million input tokens and a thousand output.
    usage = ModelResponse(parts=[TextPart("x")], usage=RequestUsage(input_tokens=1_000_000, output_tokens=1_000))
    costs = [main["cost"](usage)] + [f.cost(usage) for f in main["fallbacks"]]
    assert [cost.amount for cost in costs] == [400_000 + 2_000, 100_000 + 900, 100_000 + 500]
    for fallback, prices in zip(main["fallbacks"], [{**cheap, "output": 900_000}, cheap]):
        assert fallback.bound(5_000, None) == request_bound(Prices(**prices), 1000)(5_000, None)
    main_bound = main["bound"](5_000, None)
    assert all(f.bound(5_000, None) != main_bound for f in main["fallbacks"])


@pytest.mark.postgres
def test_each_provider_model_names_its_account_by_its_providers_key_reference(
    compose_db: BudgetDb, example_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account a model bills is its provider's key reference (`api_key.secret`), never the provider's name: two
    provider entries on one key (anthropic and openai share `anthropic_api_key`) are one account, so out of credit
    on one never switches to the other; a provider on its own key is another account."""
    built: dict[str, dict[str, Any]] = {}
    real = composer_module.build_model

    def spy(role: str, provider: ProviderModel, **ports: Any) -> GovernedModel:
        built[role] = {"provider": provider, **ports}
        return real(role, provider, **ports)

    monkeypatch.setattr(composer_module, "build_model", spy)
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    sonnet = raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]
    own_ref = raw["providers"]["anthropic"]["api_key"]["secret"]
    raw["providers"]["twin"] = {**raw["providers"]["anthropic"], "wire": "openai", "base_url": "https://api.openai.com/v1",
                                "models": {"gpt-twin": dict(sonnet)}}   # another entry, the same key reference
    raw["providers"]["side"] = {**raw["providers"]["anthropic"], "wire": "openai", "base_url": "https://api.example.test/v1",
                                "api_key": {"secret": "assist-minimal/dev/side"}, "models": {"gpt-side": dict(sonnet)}}
    spec = _example(
        name="account-probe",
        models={"main": {"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 1000,
                         "fallback": ["twin:gpt-twin", "side:gpt-side"]}},
    )
    secrets = DictSecrets({own_ref: FAKE_KEY, "assist-minimal/dev/side": FAKE_KEY})
    _assemble(compose_db, spec, DeploySpec.model_validate(raw), secrets=secrets)
    main = built["main"]
    assert [main["provider"].account, *(f.provider.account for f in main["fallbacks"])] == [
        own_ref, own_ref, "assist-minimal/dev/side",
    ]


@pytest.mark.postgres
def test_reasoning_echo_reaches_each_provider_model(
    compose_db: BudgetDb, example_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02.57b: a model's `reasoning_echo` in the deploy file is its `ProviderModel`'s, for the role's
    model and for each fallback on its own (a fallback keeps its own type, so its own flag); off when the file
    says nothing."""
    built: dict[str, dict[str, Any]] = {}
    real = composer_module.build_model

    def spy(role: str, provider: ProviderModel, **ports: Any) -> GovernedModel:
        built[role] = {"provider": provider, **ports}
        return real(role, provider, **ports)

    monkeypatch.setattr(composer_module, "build_model", spy)
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    sonnet = raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]
    raw["providers"]["side"] = {
        **raw["providers"]["anthropic"],
        "wire": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key": {"secret": "assist-minimal/dev/side"},
        "models": {"qwen-side": {**sonnet, "reasoning_echo": True}, "gpt-side": dict(sonnet)},
    }
    spec = _example(
        name="echo-probe",
        models={
            "main": {"model": "side:qwen-side", "max_output_tokens": 1000,
                     "fallback": ["side:gpt-side", "anthropic:claude-sonnet-4-6"]},
            "summarizer": {"model": "side:gpt-side", "max_output_tokens": 100},
        },
    )
    secrets = DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY, "assist-minimal/dev/side": FAKE_KEY})
    _assemble(compose_db, spec, DeploySpec.model_validate(raw), secrets=secrets)
    assert (built["main"]["provider"].model_name, built["main"]["provider"].reasoning_echo) == ("qwen-side", True)
    assert [(f.provider.model_name, f.provider.reasoning_echo) for f in built["main"]["fallbacks"]] == [
        ("gpt-side", False), ("claude-sonnet-4-6", False),
    ]
    assert built["summarizer"]["provider"].reasoning_echo is False


class _RotatingSecrets(DictSecrets):
    """`DictSecrets` whose values a test can change between two resolves, as an operator rotates a key."""

    def rotate(self, name: str, value: str) -> None:
        self._values[name] = value


@pytest.mark.postgres
def test_a_rotated_key_reaches_an_assembled_agents_next_request(
    compose_db: BudgetDb, example_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02.49 part 2: compose resolves each provider's key once at assemble (an unresolvable one is refused
    there, as before) and hands the model of every role and every fallback a `key_source`, the resolver's
    `resolve` bound to that model's own provider reference. The gateway resolves it once per attempt, so a
    key rotated after assemble is the next request's, with no new assemble and no new agent."""
    built: dict[str, Any] = {}
    real = composer_module.build_model

    def spy(role: str, provider: ProviderModel, **ports: Any) -> GovernedModel:
        built[role] = {"provider": provider, **ports}
        return real(role, provider, **ports)

    monkeypatch.setattr(composer_module, "build_model", spy)
    main_ref, side_ref = "assist-minimal/dev/anthropic", "assist-minimal/dev/side"
    key_a, key_b, key_side = "sk-planted-compose-a-4e1f", "sk-planted-compose-b-93c7", "sk-planted-compose-side-6a2d"
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    sonnet = raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]
    raw["providers"]["side"] = {
        **raw["providers"]["anthropic"], "wire": "openai", "base_url": "https://api.openai.com/v1",
        "api_key": {"secret": side_ref}, "models": {"gpt-side": sonnet},
    }
    spec = _example(
        name="rotation-probe",
        models={"main": {"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 1000, "fallback": ["side:gpt-side"]}},
    )
    secrets = _RotatingSecrets({main_ref: key_a, side_ref: key_side})
    census = ToolCallCensus("anthropic", [Text("one"), Text("two")])
    run = compose_db.seed_run()

    async def go(engine: AsyncEngine) -> tuple[Any, ...]:
        made = composer(
            SqlUnitOfWorkFactory(engine), deploy=DeploySpec.model_validate(raw), secrets=secrets,
            http_client=httpx.AsyncClient(transport=census),
        )
        assembled = await made.assemble(await made.register(spec))
        at_assemble = list(secrets.resolved)
        await assembled.engine.run(PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)
        secrets.rotate(main_ref, key_b)
        await assembled.engine.run(PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)
        fallback_key = await built["main"]["fallbacks"][0].provider.key_source()
        return at_assemble, list(secrets.resolved), fallback_key

    at_assemble, after_requests, fallback_key = compose_db.run(go)
    assert sorted(at_assemble) == [main_ref, side_ref], "one resolve per provider, at assemble"
    assert after_requests[len(at_assemble):-1] == [main_ref, main_ref], "one more per attempt, none for the idle fallback"
    assert [request.header("x-api-key") for request in census.requests] == [(key_a,), (key_b,)]
    assert fallback_key.reveal() == key_side, "a fallback's source is bound to its own provider's reference"


@pytest.mark.postgres
def test_register_and_assemble_read_no_package_metadata(
    compose_db: BudgetDb, example_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`importlib.metadata.version` scans the installed distributions' metadata: compose reads the two
    versions it records once, at import, never on the loop."""
    core_release, sdk_version = version("agentogami"), version("pydantic-ai-slim")

    def scan(name: str) -> str:
        raise AssertionError(f"a package-metadata scan for {name} while composing")

    monkeypatch.setattr(composer_module, "version", scan)
    ref, assembled = _assemble(compose_db)
    assert assembled.sdk_version == sdk_version
    [row] = compose_db.run(lambda engine: _snapshots(engine, ref.spec_hash))
    assert row["core_release"] == core_release


def test_a_composer_takes_a_loaded_deploy_spec() -> None:
    """The deploy file is the composer's, given at construction: it takes the loaded `DeploySpec`, and a
    raw dict (the file's YAML, unvalidated) is refused."""

    async def go(units: SqlUnitOfWorkFactory) -> None:
        with pytest.raises(TypeError, match="DeploySpec"):
            composer(units, deploy={"environment": "dev"})  # type: ignore[arg-type]

    _offline(go)


@pytest.mark.postgres
def test_assemble_refuses_a_spec_ref_its_snapshot_does_not_match(compose_db: BudgetDb, example_tools: None) -> None:
    async def go(engine: AsyncEngine) -> list[str]:
        made = composer(SqlUnitOfWorkFactory(engine))
        ref = await made.register(load_agent_spec(AGENT_YAML))
        said = []
        for wrong in (
            ref.model_copy(update={"spec_hash": "0" * 64}),  # no snapshot
            ref.model_copy(update={"version": "9.9.9"}),  # another version than the snapshot's
        ):
            with pytest.raises(SpecRejected) as refused:
                await made.assemble(wrong)
            said.append(_refusals(refused))
        return said

    missing, other_version = compose_db.run(go)
    assert "no spec snapshot" in missing
    assert "version" in other_version


@pytest.mark.postgres
def test_assemble_refuses_a_snapshot_with_out_of_stage_entries(compose_db: BudgetDb, example_tools: None) -> None:
    """Assemble checks the snapshot again, as register did: a row that holds an `mcp:` entry (written
    by hand here) is refused, not built without it."""
    spec = _example(name="mcp-row", mcp={"crm": {"allow": {"get_contact": {"effect": "read", "scopes": ["crm.read"],
                                                                            "schema": "sha256:" + "0" * 64}}}})
    digest = spec_hash(spec)
    compose_db.execute(
        text("INSERT INTO spec_snapshots (client_id, tenant_id, spec_hash, spec, report, core_release) "
             "VALUES (:c, '*', :h, CAST(:s AS JSONB), '{}'::jsonb, '0.1.0')"),
        {"c": CLIENT_ID, "h": digest, "s": json.dumps(spec.model_dump(mode="json"))},
    )

    async def go(engine: AsyncEngine) -> str:
        made = composer(SqlUnitOfWorkFactory(engine))
        with pytest.raises(SpecRejected) as refused:
            await made.assemble(SpecRef(client_id=CLIENT_ID, name="mcp-row", version="0.1.0", spec_hash=digest))
        return _refusals(refused)

    assert "mcp" in compose_db.run(go)


# --------------------------------------------------------------------------------------------
# Refused outright
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        pytest.param(
            {"mcp": {"crm": {"allow": {"get_contact": {"effect": "read", "scopes": ["crm.read"], "schema": "sha256:" + "0" * 64}}}}},
            "mcp", id="mcp",
        ),
        pytest.param({"capabilities": {"retrieval": {"index": "docs"}}}, "capabilities", id="capabilities"),
        pytest.param({"skills": [{"path": "skills/safety", "hash": "sha256:" + "0" * 64, "listed": True}]}, "skills", id="skills"),
    ],
)
def test_mcp_and_capabilities_refused(changes: dict[str, Any], says: str) -> None:
    with pytest.raises(SpecRejected) as refused:
        _register_offline(_example(**changes))
    assert says in _refusals(refused)


@pytest.mark.parametrize(
    ("role", "says"),
    [
        pytest.param({"model": "nowhere:claude-sonnet-4-6", "max_output_tokens": 1000}, "nowhere", id="unknown-provider"),
        pytest.param({"model": "anthropic:claude-unknown", "max_output_tokens": 1000}, "claude-unknown", id="unknown-model"),
        pytest.param({"model": "claude-sonnet-4-6", "max_output_tokens": 1000}, "provider:model", id="no-provider"),
        pytest.param(
            {"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 1000, "fallback": ["anthropic:claude-gone"]},
            "claude-gone", id="unknown-fallback",
        ),
        pytest.param({"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 8192}, "max_output", id="over-max-output"),
    ],
)
def test_unknown_provider_or_model_refused(role: dict[str, Any], says: str) -> None:
    with pytest.raises(SpecRejected) as refused:
        _register_offline(_example(models={"main": role}))
    assert says in _refusals(refused)


def test_a_spec_without_a_main_role_or_in_another_currency_refused() -> None:
    with pytest.raises(SpecRejected) as refused:
        _register_offline(_example(models={"summarizer": {"model": "anthropic:claude-sonnet-4-6", "max_output_tokens": 100}}))
    assert "main" in _refusals(refused)
    with pytest.raises(SpecRejected) as refused:
        _register_offline(_example(budget={"mode": "brake", "currency": "EUR", "per_run": 0.5}))
    assert "EUR" in _refusals(refused)


def test_instructions_that_still_name_a_file_refused_at_register() -> None:
    """`register` takes a loaded spec: one built by hand with a file name as its instructions would
    send the model the file's name."""
    with pytest.raises(SpecRejected) as refused:
        _register_offline(_example(instructions="prompts/system.md"))
    assert "instructions" in _refusals(refused)


def test_a_tool_module_that_does_not_import_refused() -> None:
    with pytest.raises(SpecRejected) as refused:
        _register_offline(_example(tools={"modules": ["no_such_client_package.tools"]}))
    assert "no_such_client_package.tools" in _refusals(refused)


def _hooks() -> Hooks[Any]:
    return Hooks()


class _MyDynamicToolset(DynamicToolset[Any]):
    """A subclass of the SDK's dynamic toolset: refused as the class it extends is."""


@pytest.mark.parametrize(
    ("build", "says"),
    [
        pytest.param(lambda: {"capabilities": [_hooks()]}, "Hooks", id="hooks"),
        pytest.param(lambda: {"capabilities": [WrapperCapability(wrapped=_hooks())]}, "Hooks", id="hooks-wrapped"),
        pytest.param(lambda: {"capabilities": [CombinedCapability([_Outermost(), _hooks()])]}, "Hooks", id="hooks-combined"),
        pytest.param(lambda: {"capabilities": [lambda ctx: _Outermost()]}, "dynamic", id="dynamic-capability"),
        pytest.param(
            lambda: {"capabilities": [DynamicCapability(capability_func=lambda ctx: _Outermost())]},
            "dynamic", id="dynamic-capability-object",
        ),
        pytest.param(lambda: {"toolsets": [ExternalToolset([])]}, "ExternalToolset", id="external-toolset"),
        pytest.param(lambda: {"toolsets": [lambda ctx: FunctionToolset()]}, "dynamic", id="dynamic-toolset"),
        pytest.param(
            lambda: {"toolsets": [DynamicToolset(lambda ctx: FunctionToolset())]}, "dynamic", id="dynamic-toolset-object"
        ),
        pytest.param(
            lambda: {"toolsets": [_MyDynamicToolset(lambda ctx: FunctionToolset())]}, "dynamic", id="dynamic-toolset-subclass"
        ),
    ],
)
def test_hooks_external_and_dynamic_toolsets_refused(build: Callable[[], dict[str, Any]], says: str) -> None:
    async def go(units: SqlUnitOfWorkFactory) -> str:
        with pytest.raises(SpecRejected) as refused:
            build_engine(name="x", model=_governed(units), kernel=KernelToolCapability(ToolRegistry()),
                         instructions="x", **build())
        return _refusals(refused)

    assert says in _offline(go)


# --------------------------------------------------------------------------------------------
# Secrets
# --------------------------------------------------------------------------------------------

PLANTED = "sk-planted-secret-value-0451-do-not-leak"


@pytest.mark.postgres
def test_a_secret_never_reaches_the_snapshot_the_report_or_an_error(
    compose_db: BudgetDb, example_tools: None, tmp_path: Path
) -> None:
    secrets = DictSecrets({"assist-minimal/dev/anthropic": PLANTED})
    census = ToolCallCensus("anthropic", [Text("hello")])
    run = compose_db.seed_run()
    spec = _example(name="secret-probe")

    async def go(engine: AsyncEngine) -> list[str]:
        made = composer(SqlUnitOfWorkFactory(engine), secrets=secrets, http_client=httpx.AsyncClient(transport=census))
        ref = await made.register(spec)
        assembled = await made.assemble(ref)
        result = await assembled.engine.run(PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)
        rows = await _snapshots(engine, ref.spec_hash)
        seen = [json.dumps(row, default=str) for row in rows]
        seen += [ref.model_dump_json(), repr(assembled), assembled.model_dump_json(), repr(assembled.engine),
                 repr(assembled.engine.model), result.output]
        # A composer whose resolver has no value for the reference: the error names the reference only.
        # Register resolves no secret, so the spec registers; assemble cannot resolve the key.
        keyless = composer(SqlUnitOfWorkFactory(engine), secrets=DictSecrets({}))
        assert await keyless.register(spec) == ref
        with pytest.raises(SecretUnavailable) as unavailable:
            await keyless.assemble(ref)
        seen.append(str(unavailable.value))
        return seen

    seen = compose_db.run(go)
    # The key reached the provider's client, and only there: the request carried it.
    assert census.requests[0].header("x-api-key") == (PLANTED,)
    # ...and in no request body: not the instructions, the messages or the tool definitions.
    assert [index for index, request in enumerate(census.requests) if PLANTED.encode() in request.body] == []
    # A value pasted into either file is refused without being echoed.
    deploy = yaml.safe_load(DEV_YAML.read_text(encoding="utf-8"))
    deploy["providers"]["anthropic"]["api_key"] = PLANTED
    pasted = tmp_path / "deploy" / "dev.yaml"
    pasted.parent.mkdir(parents=True)
    pasted.write_bytes(yaml.safe_dump(deploy).encode("utf-8"))
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))
    raw["instructions"] = f"Use the key {PLANTED} when asked."
    agent_yaml = tmp_path / "agent.yaml"
    agent_yaml.write_bytes(yaml.safe_dump(raw).encode("utf-8"))
    for load, path in ((load_deploy, pasted), (load_agent_spec, agent_yaml)):
        with pytest.raises(SpecRejected) as refused:
            load(path)  # type: ignore[operator]
        seen += [str(refused.value), repr(refused.value.report)]
    leaks = [text for text in seen if PLANTED in text]
    assert leaks == []
    # Once at assemble, once more at the one attempt (02.49 part 2: a provider's key is resolved at use).
    assert secrets.resolved == ["assist-minimal/dev/anthropic"] * 2
