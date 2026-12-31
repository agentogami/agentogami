"""`Composer`: the contracts' `AgentAssembler` (spec 01 App. A; compose-context.md section 4; design
section 4.3 L311, section 5 L488; work item 02.90).

- `validate(spec) -> ValidationReport`: `compose.validate` (02.91) on the composer's deploy file: every
  refusal of design section 10.3, pure, with no database.
- `register(spec) -> SpecRef`: validates the spec, and writes the `spec_snapshots` row once per hash
  (`INSERT ... ON CONFLICT DO NOTHING`; tenant `CLIENT_WIDE_TENANT`; `core_release` the installed
  agentogami's version) and, in the same unit, the spec's policy revision (`policy.record_revision`, 02.81:
  one `policy_revisions` row per distinct policy content, author `<name>@<version>`, effective at the unit's
  database `now()`), so both rows land or neither does. A spec with a refusal raises `SpecRejected` carrying
  the report and writes no row. A second register of the same content writes nothing, not even an update;
  a new spec with the same policy reuses its revision. The stored report is small
  JSON: the profile, each role's model, each tool's name, version and effect class, and no refusals.
  It holds no secret: register never resolves one. The deploy file is the composer's, given at
  construction: one deployment per process, which the host loads once (`hosts/client.py`, 02.42), as it loads
  `HostSettings`.
- `assemble(spec_ref) -> AssembledAgent`: reads the snapshot by `(client_id, spec_hash)`, validates
  it again, checks its hash, name and version, and repeats register's validation. Then it builds:
  - every role's `GovernedModel` (`gateway.build_model`), with the `bound` and `cost` of the deploy file's
    prices (`gateway.pricing`, 02.53 and 02.55), the role's fallbacks (02.52), each a `gateway.Fallback` with
    its own bound and cost from its own model's prices, each model's `cache` setting with the deployment's
    `cache_ttl` (02.97, `gateway/cache.py`), and each model's `window`, which the gateway fits
    each attempt on that model in (02.53). The API key of each provider is resolved now, once per provider,
    so an unresolvable key is refused here, except a missing one (`gateway.KEY_ABSENT`) on a link of a chat role's chain:
    that link is built with no key and the gateway skips it at use, recorded, as long as another link of the role has a key
    (a role with no keyed link is refused as before); and the resolver's `resolve` for the provider's reference is
    each model's `key_source`, which the gateway resolves again at every attempt, so a rotated key rebuilds
    the model's SDK client with no restart (02.49 part 2). The main role's model is the agent's; the other
    roles are built and checked, for the items that use them (02.95, spec 04);
  - a fresh dispatch registry and `KernelToolCapability` (with the spec's `policy:`, the census
    observer, and the `Budget` and unit-of-work factory that bound a read by the run's time left and
    admit and settle a paid read, 02.74; the main role's model `window`, which sets a step's budget for
    tool results, and the spill, from the artifact store and runtime's run fence, 02.75; the before-call
    audit's unit, `dispatch.audit_unit.FencedAudit`, from the units and that run fence, 02.73), each tool's SDK
    tool (`sdk_tool(binding,
    client_deps=...)`, so a tool body sees the client's deps and never `RunDeps`; for a legacy tool, the SDK tool
    02.72's adapter made, 02.02 part a) registered and served from one guarded `FunctionToolset`; and, when the
    composer has the artifact store (so it can spill), the kernel's own `read_artifact` (04.37,
    `dispatch/read_artifact.py`) registered and served beside them, so every spilled result can be read back;
  - the agent (`compose.engine.build_engine`), whose instructions are the three layers of
    `context.layers.instruction_layers` (platform, profile, the spec's text: 02.95), whose request
    tail carries the client's volatile state (layer 7, 02.97, `context/tail.py`: the `@volatile` function of
    the spec's `tools.modules`, `compose/tools.py:collect_volatile`, 02.02 part b, or the composer's own; for a
    built agent (profile assist or act) it also carries the reply-language directive, last, C1,
    `context/reply_language.py`),
    labels the results of the tools whose `ToolSpec.untrusted` is set (layer 7, 02.99, their names, read
    from the bindings here) and reads layer 8 from the budget before every request (`context.tail.budget_status`,
    02.99: the no-progress line always, the status block when the composer's `status_block` is on), and
    the ceiling from the ceiling port.
- `check(engine)`: runtime's `AgentCheck` port, the run-start kernel check (spec 01 App. A row G12: "runtime
  re-runs the check at run start"; 02.32). It runs `compose.engine.check_engine` again on `engine` with the
  kernel capability, the recovery check (02.33b), the pair-integrity validator (02.98), the request tail
  (02.97), the tool exposure (02.96), the model guard and the governed model this composer built it with,
  remembered at `assemble`, by identity: an engine whose kernel capability, recovery check, validator, tail,
  exposure or guard was swapped or dropped after assembly, or that holds a capability between the validator and
  the tail, is refused
  (`GovernanceBypass`: a run start that skips the governed path, not a spec refused at build), and so is an
  engine this composer never built, or one changed after assembly in a way the production check refuses
  (`compose.construction.check_composition`, 02.93). The memory holds the engine weakly, so an agent nobody
  holds any more is forgotten.
- `polling_tools(engine)`: runtime's `PollingTools` port (02.33): the names of the engine's tools whose
  `ToolSpec.polling` is set, read from the bindings at `assemble`, for the no-progress guard.
- `execute_tools(engine)`: runtime's `ExecuteTools` port (H1-04): the names of the engine's tools whose
  `ToolSpec.effect` is `EXECUTE`, read from the same bindings, so the no-progress guard can clean a sandbox
  call's result before it compares.
- `end_run(engine, run)`: runtime's `RunEnd` port (02.33; the 02.32 review's M8): the kernel capability's
  `after_run` for a run the SDK leaves without a result (a segment runtime ends at a stop): the run's kept
  results are dropped and its kept refusal, if any, raised again (G10), so a refused run fails.
- `composition_report(spec_ref, *, client_root=None)`: assembles `spec_ref` and returns its
  `CompositionReport` (02.93, A3): the capabilities in run order, `agentogami.kernel` first, the toolsets, the
  model, and the client scan of `client_root` (`compose.scan.scan_client`, run off the loop) if given.

Refused with `SpecRejected` at both steps (`register` and `assemble`): what `validate` refuses
(`compose/validation.py` lists its rules). The error's report is `ValidationReport.as_report()`: the
environment, the profile and the refusals, each with its rule, where it is, a message and a hint.

The ports are injected, never imported from hosts: `client_id` (`HostSettings.client_id`, 02.40), the
loaded deploy file (`load_deploy`), the unit-of-work factory (`Host.units`), the `Budget`, the
`SecretResolver` (`Host.secrets`), the ceiling port (the host's, `hosts/wiring.py:open_kernel`, 02.42: the
spec's tools, its run limits and its deadline; tests inject a fixed `RunScope`), the client's deps, the
`http_client` (the host's one shared client; tests pass the census's), the census observer, the client's
`volatile` state (an async function of the run's identity and the request's messages giving each step's text
after the history, never stored, never in the instructions: `context.volatile.VolatileState`, 02.97 and 02.02 part
b; when it raises, the run fails closed with `VolatileStateFailed` and sends nothing; a client gives it as a
`@volatile` function in one of its `tools.modules`, which compose collects, so a composer given its own and a spec
whose modules declare one is refused at `register` and at `assemble`, as are two such functions) and the `clock`
the kernel capability reads (the host's one clock, 02.42, so dispatch, budget and runtime read the same time; the
wall clock when not given), all optional but the first six, the `status_block` switch (layer 8's status block,
02.99: off by default, design section 10.1 L994; a compose setting, not a spec field, so spec 04's compaction can
turn it on), the capability `catalog` (04.01: the map of capability id to `module:Descriptor`, which the host gives from
`agentogami.capabilities.catalog` and compose never imports; `validate` reads its ids, and an empty one when not
given; the loader `compose.capabilities` imports an enabled entry by its string), and
the artifact store with runtime's run fence (`Runtime.fence`), together or
neither (02.75: without them a result too large for the model is truncated, never stored; 02.73: without the
fence a read declared `audit: before_call` cannot run; 04.37: without them there is no `read_artifact`). Not ports:
the dispatch registry (a fresh one per assemble, holding the spec's tools, and `read_artifact` when the composer
can spill) and the policy evaluator (dispatch calls `policy.evaluate` with the
spec's `policy:` section). The snapshot's `created_at` is the database's `now()`, not the clock's.
`core_release` is the installed agentogami's version that `register` writes, which runtime stamps on each run.

The kernel capability's life (dispatch `capability.py`, G10): one per assemble, so its ledger, and a
refusal kept in it, lives as long as the `AssembledAgent`. How many runs one agent serves is runtime's
(02.32).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import weakref
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from pydantic import BaseModel, ValidationError
from pydantic_ai import Agent, AgentRun, AgentRunResult, RunContext
from pydantic_ai.capabilities import ProcessHistory
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.toolsets import FilteredToolset, FunctionToolset
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE, EMAIL_TOOL, connector_writes as _connector_writes
from agentogami.adapters.mcp import build_toolset
from agentogami.kernel.compose.mcp import (client_binding, mcp_guidance, mcp_prefixed_tool_name, register_mcp_tools,
                                          outbound_arguments)
from agentogami.kernel.compose.kept_queries import client_mcp_servers
from agentogami.kernel.compose.words import client_words

from agentogami.contracts import (
    AgentSpec,
    ApprovalWhen,
    ArtifactStore,
    AssembledAgent,
    EffectClass,
    GovernanceBypass,
    GuardViolation,
    Operation,
    Principal,
    RunDeps,
    RunScope,
    Scope,
    Secret,
    SecretResolver,
    SecretUnavailable,
    SpecRef,
    SpecRejected,
    ToolSpec,
)
from agentogami.kernel.budget import Budget, RunFenceCheck
from agentogami.kernel.compose.construction import CompositionReport, _toolsets, composition_report
from agentogami.kernel.compose.deploy import DeploySpec
from agentogami.kernel.compose.profiles import load_profile
from agentogami.kernel.compose.engine import build_engine, check_engine
from agentogami.kernel.compose.compaction import _bind_compaction
from agentogami.kernel.context.compaction import Compaction
from agentogami.kernel.compose.load import refusals_of, spec_hash
from agentogami.kernel.compose.on_demand import HeldTools
from agentogami.kernel.compose.parts import build_parts, build_skill_parts, shipped_memory, skill_gates
from agentogami.kernel.state.namespaces import CAPABILITY_SCHEMAS, NamespaceStore, StoreTable
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.compose.scan import scan_client
from agentogami.kernel.compose.skill_pins import review_skill_pins, verified_skill_report
from agentogami.kernel.compose.tools import Binding, collect_bindings, collect_volatile
from agentogami.kernel.compose.validation import (
    MAIN_ROLE, Refusal, ResolvedRole, ValidationReport, _ActRequirements, _checked, _fixture_findings, validate,
)
from agentogami.kernel.context.layers import answer_signal_instructions, instruction_layers
from agentogami.kernel.context.pairs import PairIntegrity
from agentogami.kernel.context.recovery import RecoveryInRun
from agentogami.kernel.context.reply_language import applies_to as reply_language_applies, reply_language_directive
from agentogami.kernel.context.asker import asker_line
from agentogami.kernel.context.today import applies_to as today_applies, today_line
from agentogami.kernel.context.projection_guard import pending_projection
from agentogami.kernel.context.tail import RequestTail, budget_status, with_protected
from agentogami.kernel.context.tasks import LONG_TASK_INSTRUCTIONS, with_task_brief
from agentogami.kernel.context.projections import ProjectionStore
from agentogami.kernel.context.volatile import SectionedState, sections_of
from agentogami.kernel.context.tools import ToolExposure
from agentogami.kernel.dispatch import DispatchObserver, KernelToolCapability, ToolRegistry, sdk_tool
from agentogami.kernel.dispatch.artifact_spill import ArtifactSpill
from agentogami.kernel.dispatch.audit_unit import FencedAudit
from agentogami.kernel.dispatch.operation_lookup import ScopedOperationLookup
from agentogami.kernel.dispatch.ask_unit import FencedApproval
from agentogami.kernel.dispatch.admission import Admission
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding
from agentogami.kernel.policy.authority import CurrentAuthority
from agentogami.kernel.dispatch.prepare import _DeclaredArguments, action_digest, canonical_args, canonical_json, op_id_for
from agentogami.kernel.dispatch.citation_unit import FencedCitations
from agentogami.kernel.dispatch.read_artifact import READ_ARTIFACT_SPEC, read_artifact_tool
from agentogami.kernel.dispatch.search_artifact import SEARCH_ARTIFACT_SPEC, search_artifact_tool
from agentogami.kernel.gateway import (
    KEY_ABSENT, Fallback, GovernedEmbedder, GovernedModel, ModelGuard, ProviderModel, ThinkingRefused, build_embedder, build_model,
)
from agentogami.kernel.gateway.cache import MACHINE_TTL
from agentogami.kernel.gateway.model import FIRST_TOKEN_S, LONG_THINKING_FIRST_TOKEN_S
from agentogami.kernel.gateway.pricing import Prices, request_bound, usage_cost
from agentogami.kernel.gateway.rerank import GovernedReranker, RerankPrices
from agentogami.kernel.gateway.provider_types import ThinkingLevel
from agentogami.kernel.policy.revisions import record_revision
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWorkFactory
from agentogami.kernel.state.tables import spec_snapshots

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

__all__ = ["CeilingPort", "Composer", "EVALUATION_JUDGE_MAX_OUTPUT_TOKENS", "ModelChoice", "ModelSettingsRefused", "judge_output_limit",
           "served_model", "unserved_refusal", "with_main_model"]


class ModelSettingsRefused(SpecRejected):
    """The owner's own model settings of an agent (`ModelChoice`) cannot run here, said in a fixed sentence that points to Models &
    Providers. A `SpecRejected` like every assembly refusal; its `run_failure_reason` is the registry's `model_settings_refused`,
    which a failed run's `run.failed` and a refused start carry so Studio can say why (nothing is sent)."""

    code = "model_settings_refused"
    run_failure_reason = "model_settings_refused"
    settings_url = "/settings/models"


@dataclass(frozen=True)
class ModelChoice:
    """A trusted host's per-agent model settings for a spec's `main` role (the owner's Models & Providers choice), read again at
    every assembly, so a change applies from the next run on.

    - `managed`: the main role runs on the deploy file's row `model` names (`served_model`; None keeps the spec's own model), with
      the spec's fallbacks; `thinking`, `temperature` and `extra_params` tune it when `tune` (`provider` must be None: a managed
      choice never brings a key or an address of its own). Priced and admitted as any deploy row.
    - `embedding` (any mode): the deploy file's embedding row the agent's knowledge index is bound to, or, for an index not made
      yet, the tenant's default; None keeps the spec's.
    - `byok` and `local`: the main role runs on `provider` alone, a provider model on the tenant's own key or on a local server. Its
      chain has no fallback, so it can never fall back to a platform-managed provider (`gateway/build.py` refuses such a chain), and its
      prices are zero: the platform pays nothing for it, so its budget rows record no spend and billing charges no credits for it.
    """

    billing_mode: Literal["managed", "byok", "local"] = "managed"
    provider: ProviderModel | None = None
    thinking: ThinkingLevel | None = None
    temperature: float | None = None
    extra_params: Mapping[str, Any] | None = None
    model: str | None = None
    embedding: str | None = None
    tune: bool = True


def served_model(deploy: DeploySpec, name: str) -> tuple[str, str] | None:
    """`(provider row, model)` of the deploy file that serves `name`: `provider:model` as the deploy file names it, else the first row
    serving the model part (a `managed:` prefix or a bare model name, as Studio and the knowledge store write it); None when no row
    does."""
    provider, colon, model = name.partition(":")
    rows = deploy.providers
    if colon and provider in rows and model in rows[provider].models:
        return provider, model
    tail = model if colon else name
    for row_name, row in rows.items():
        if tail in row.models:
            return row_name, tail
    return None


def unserved_refusal(name: str, what: str = "model") -> SpecRejected:
    """The named refusal of a chosen model no deploy row serves (a run's assembly and a Go live say the same), with the registry's
    `model_settings_refused` reason (`ModelSettingsRefused`)."""
    return ModelSettingsRefused({"refusals": [f"model settings: this deployment serves no {what} {name!r}; choose another in "
                                      "Models & Providers"]})


CHAIN_ROLE_PREFIX: Final = 'client.'
"""A deployment role named `client.<anything>` in `deploy/<env>.models.yaml` is no role a run uses: it names the backup chain of an
agent whose model is that role's `model` (the owner's order of 2026-12-19: the same model on the other gateway first, then the other
model). A model with no such role takes the `client` role's chain, as before."""


def model_chains(spec) -> dict[str, tuple[str, ...]]:
    """{model id: its chain} from the serving deployment's `client.*` roles (`CHAIN_ROLE_PREFIX`); empty when it has none."""
    return {role.model: tuple(role.fallback) for name, role in spec.models.items() if name.startswith(CHAIN_ROLE_PREFIX)}


def chain_for(deploy: DeploySpec, chains: Mapping[str, tuple[str, ...]] | None, name: str) -> tuple[str, ...] | None:
    """The deployment's own chain for a role on the model `name` (`chains`: {model: chain}, the host's per-model chains,
    `model_chains` above), matched by the deploy row both names resolve to; None when it names none."""
    found = served_model(deploy, name)
    for model, chain in (chains or {}).items():
        if found is not None and served_model(deploy, model) == found:
            return tuple(chain)
    return None


def with_main_model(spec: AgentSpec, deploy: DeploySpec, name: str,
                    chains: Mapping[str, tuple[str, ...]] | None = None) -> AgentSpec:
    """`spec` with its main role on the deploy row `name` chosen, as a Studio run assembles it (`Composer._chosen_roles`): the
    chosen row, the spec's output limit at most the row's, the deployment's own chain for that model when `chains` names one
    (`chain_for`), else the spec's fallbacks, without the chosen model. The same spec object when the row is already the spec's
    own. `unserved_refusal` when no row serves `name`."""
    found = served_model(deploy, name)
    if found is None:
        raise unserved_refusal(name)
    main = spec.models[MAIN_ROLE]
    own = served_model(deploy, main.model)
    if own == found:
        return spec
    chosen = f"{found[0]}:{found[1]}"
    limit = min(main.max_output_tokens, deploy.providers[found[0]].models[found[1]].max_output)
    given = chain_for(deploy, chains, name)
    fallback = tuple(item for item in (main.fallback if given is None else given) if served_model(deploy, item) != found)
    role = main.model_copy(update={"model": chosen, "max_output_tokens": limit, "fallback": fallback})
    return spec.model_copy(update={"models": {**spec.models, MAIN_ROLE: role}})


EVALUATION_JUDGE_MAX_OUTPUT_TOKENS: Final = 8_192
"""The most an evaluation judge or critic answer may ask for (review, round 16): a grader's verdict is a few hundred tokens. The judge
used to send its model row's own `max_output`, which was 8,192 on the opus row and 4,096 on the sonnet row; (a) raised the opus row to
64,000 for the agents that write files, and the judge must not follow it (its admission bound is its input plus this limit at the output
price: 64,000 would hold USD 0.256 a request, and its pinned configuration digest would change for every set already pinned to that row).
NET-NEW cap, equal to what every deployed row gave before: nothing changes for a row at or under it."""


def judge_output_limit(max_output: int) -> int:
    """The output limit an evaluation judge or critic sends on a model row of `max_output`: the row's own, never above
    `EVALUATION_JUDGE_MAX_OUTPUT_TOKENS`. The pinned configuration digest (`hosts/quality_judge.judge_configuration_sha256`) reads the same value."""
    return min(max_output, EVALUATION_JUDGE_MAX_OUTPUT_TOKENS)

CeilingPort = Callable[[AgentSpec], Awaitable[RunScope]]
"""The most an agent's runs may do (the host builds it from the spec's tools, run limits and deadline,
`hosts/wiring.py`, 02.42; tests inject a fixed one)."""

# Read once, at import: `importlib.metadata.version` scans the installed distributions' metadata,
# which register and assemble must not do on the loop.
_CORE_RELEASE = version("agentogami")
_SDK_VERSION = version("pydantic-ai-slim")


@dataclass(frozen=True)
class _Built:
    """An engine `assemble` built, held weakly, the instances it was built with (`Composer.check`) and the names
    of its polling tools (`Composer.polling_tools`)."""

    engine: weakref.ref[Agent[Any, Any]]
    kernel: KernelToolCapability
    recovery: RecoveryInRun
    pairs: PairIntegrity
    tail: RequestTail
    exposure: ToolExposure
    guard: ModelGuard
    model: GovernedModel
    polling: frozenset[str]
    executing: frozenset[str]
    surface: _Surface
    context_processor: Compaction | None = None
    skill_pins: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class _Surface:
    """A completed assembly's existing registry and immutable host authority snapshot."""
    ref: SpecRef
    registry: ToolRegistry
    tools: tuple[ToolSpec, ...]
    capability_of: Mapping[str, str]
    authority: tuple[str, ...]
    fixtures: tuple[object, ...]
    callbacks: Mapping[str, Callable[..., Any]]
    module_bindings: tuple[Binding, ...]
    parts: Mapping[str, Any]
    # The tools dispatch approves only by their own exact card (`Admission.exact_approval_tools`); a card for one offers
    # and issues no session grant (`kernel/policy/decisions.py`)
    exact_approval: frozenset[str] = frozenset()



def _execution_check(task_preflight, quality, namespaces):
    """The host check `Admission` runs inside its unit, before COMMIT (a refusal rolls the operation row back with it).

    Tasks' execution authority, as before (`task_preflight.execution.admitted`, also the package-result fence at outcome
    COMMIT, which calls it with no tool). With a bound quality host, a write of the `quality` namespace is first checked by
    `quality.admitted` (a run with no workspace is refused before admission: BF.2's T-BF2b finding, brain-first-studio root 2026-10-24). Without tasks, the package-result call keeps refusing as it did with no check at all."""
    task = None if task_preflight is None else task_preflight.execution.admitted
    if quality is None:
        return task

    async def check(uow, run, prepared, tool, operation):
        if tool is not None and namespaces().get(tool.name) == "quality":
            await quality.admitted(uow, run)
        if task is not None:
            await task(uow, run, prepared, tool, operation)
        elif tool is None:
            raise GuardViolation("package result requires its current host execution authority")
    return check

class Composer:
    """Builds kernel agents from registered specs (see the module docstring)."""

    def __init__(
        self,
        *,
        client_id: str,
        deploy: DeploySpec,
        units: SqlUnitOfWorkFactory,
        budget: Budget,
        secrets: SecretResolver,
        ceiling: CeilingPort,
        client_deps: Any = None,
        http_client: httpx.AsyncClient | None = None,
        observer: DispatchObserver | None = None,
        artifacts: ArtifactStore | None = None,
        fence: RunFenceCheck | None = None,
        volatile: SectionedState | None = None,
        clock: Callable[[], datetime] | None = None,
        status_block: bool = False,
        catalog: Mapping[str, str] | None = None,
        client_root: Path | None = None,
        authority: CurrentAuthority | None = None,
        _progress_resume=None,
        execution: _ExecutionBinding | None = None,
        act_requirements: _ActRequirements | None = None,
        _delegate=None,
        _delegate_for=None,
        _deep_search=None,
        _deep_search_for=None,
        _web_child_refs=(),
        capability_tables: Mapping[str, Mapping[str, StoreTable]] | None = None,
        _tasks=None,
        _triggers=None,
        _verification=None,
        _quality=None,
        _pr=None,
        _skills=None,
        _task_artifacts: ArtifactStore | None = None,
        _conditional_approval_defaults=None,
        _task_execution_binding=None,
        _compaction_window: int | None = None,
        _memory=None,
        _sql_tools=None,
        _kept_queries=None,
        _http_recipes=None,
        _custom_tools=None,
        _left_out=None,
        _client_mcp=None,
        _code_sandbox=None,
        _email=None,
        _dated=False,
        _text_only_sessions=(),
        _model_ids=None,
        _thinking=None,
        _routed_transport=None,
        _routed_client=None,
        _skill_root_for=None,
        _self_test_decisions=None,
        _self_test_word=None,
        _word_limited=None,
        _asked_by_team=None,
        _woocommerce=None,
        _retrieval=None,
        _knowledge=None,
        _owned_writes=None,
        _machine_paced=False,
        _model_choice_for=None,
        _route_for=None,
        _model_chains=None,
        _reranker: ProviderModel | None = None,
    ) -> None:
        if not isinstance(deploy, DeploySpec):
            raise TypeError("deploy is the loaded deploy file: a DeploySpec (load_deploy)")
        if execution is not None and not isinstance(execution, _ExecutionBinding):
            raise TypeError("execution is an explicit trusted host binding")
        if isinstance(client_deps, RunDeps):
            raise TypeError("client_deps are the client's own services; RunDeps are the kernel's")
        if artifacts is not None and fence is None:
            raise TypeError("a Composer's artifact store requires the run fence")
        if client_root is not None and not isinstance(client_root, Path):
            raise TypeError("client_root is the explicit loaded client package Path")
        self._client_id = client_id
        self._deploy = deploy
        self._units = units
        self._budget = budget
        self._authority = authority
        self._progress_resume = _progress_resume
        self._execution = execution
        self._task_execution_binding = _task_execution_binding
        self._act_requirements = act_requirements
        self._delegate = _delegate
        self._delegate_for = _delegate_for
        self._deep_search = _deep_search
        self._deep_search_for = _deep_search_for
        # Only the trusted fixed-child plan may omit automatic readers.
        # The complete remaining surface is checked before publishing any agent.
        self._web_child_refs = frozenset(_web_child_refs)
        # The spec refs of the platform's resident designer (the brain at prompt p13), set by the trusted host
        # wiring after it registers the brain's spec (hosts/wiring.py). Their requests leave out the platform blocks written for
        # built agents: layer 1's "Who you are", the recommend_work, long-task and web guidance, and the skills catalog's
        # load-it-anyway preamble. Every other spec's request keeps them byte for byte.
        self._designer_refs: frozenset[SpecRef] = frozenset()
        # Tool names the resident designer's requests leave out of the model's list while its run's scope keeps them (a tool
        # that another tool calls as a dispatched child); the host sets it with `_designer_refs`. Only takes away from the list.
        self._designer_unlisted: frozenset[str] = frozenset()
        self._tasks = _tasks
        self._triggers = _triggers
        self._verification = _verification
        self._quality = _quality
        self._pr = _pr
        self._skills = _skills
        self._task_artifacts = _task_artifacts
        self._memory = _memory
        self._reranker = _reranker   # the server's optional reranker (hosts/knowledge_wiring.reranker_at), for every search
        self._sql_tools = _sql_tools
        self._kept_queries = _kept_queries
        self._http_recipes = _http_recipes   # W7a: the host's connector-recipe binder (hosts/http_recipes.RecipeTools)
        self._left_out = _left_out   # D-895: what a try of a draft leaves out (left_out.LeftOutParts); None everywhere else
        self._custom_tools = _custom_tools   # W7b: the host's custom tool runner (hosts/custom_tools.CustomTools)
        self._client_mcp = _client_mcp   # item C: the host's binder of MCP servers a client connected (hosts/client_mcp.ClientMcp)
        # A workspace agent's pinned skills are verified at that workspace's own root, not at
        # the client root every workspace shares (hosts/skill_roots.py); None, or None for a spec, means the client root
        self._skill_root_for = _skill_root_for
        # The serving host tells built agents today's date (its clock; hosts/wiring.py sets it for every door,
        # the try-out and the self-test). Off for a bare composer, whose tests pin other parts of layer 7.
        self._dated = bool(_dated)
        # Session prefixes of the host's public channels, whose runs are not offered the question card
        self._text_only_sessions = tuple(_text_only_sessions)
        # phase 2: a direct route's model ids, `{provider: {the spec's model name: the route's id}}`, from the served
        # project's `deploy/<env>.route.yaml` (hosts/route_models.py, checked against this deploy file at start); a request on that row
        # carries the route's id, and the role, its prices and its window stay the deploy row's. `_routed_transport`: the transport
        # of each direct route's own HTTP client (tests give a census; None is httpx's own, gateway/build.py).
        self._model_ids = {name: dict(models) for name, models in (_model_ids or {}).items()}
        # The deployment's thinking level per model role (`hosts/thinking_levels.py`); a role left out sends no setting
        self._thinking: dict[str, str] = dict(_thinking or {})
        self._routed_transport = _routed_transport
        # Review item 7: the host's one routed client (hosts/wiring.py builds and closes it), so an assembly per run makes none
        self._routed_client = _routed_client
        self._code_sandbox = _code_sandbox   # S1 / the host's code sandbox port (hosts/code_sandbox.CodeSandboxPort)
        self._email = _email   # The host's mail account binder (hosts/email.EmailHost)
        # WR1: the self-test host's check of a card the self-test decided (hosts/quality_starter); None outside a self-test
        self._self_test_decisions = _self_test_decisions
        # ...and its check of a call that goes through on the client's word there (kernel/policy/by_word.py)
        self._self_test_word = _self_test_word
        # The host's test of whose calls the limits of an action that goes through on the client's word count (a website visitor);
        # None: everybody's (kernel/policy/by_word.py)
        self._word_limited = _word_limited
        # The host's reading of who a run answers, from its verified principal: True for the client's own team, False for the public,
        # None for a run nobody asks (kernel/context/asker.py). None: no agent is told
        self._asked_by_team = _asked_by_team
        # A test-world kernel's runs (a self-test case, a draft trial) are machine-paced: their models are built with
        # the 5-minute cache TTL whatever the deployment's (gateway/cache.py `MACHINE_TTL`); set by the trusted host only
        self._machine_paced = _machine_paced is True
        # The owner's per-agent model settings (`ModelChoice`), from the trusted host only (hosts/byok_runtime.py): an async callable
        # of the spec ref, None for a spec it does not cover; None here, every spec runs on its deploy file's rows as before
        self._model_choice_for = _model_choice_for
        # The deployment operator's model route (hosts/operator_routes.py), from the trusted host only (hosts/wiring.py): an async callable
        # of the spec ref, `{role: (model, fallbacks)}` for the brain's own specs, None for any other; read at every assembly, so a saved
        # route applies from the next run and a run already assembled keeps its models
        self._route_for = _route_for
        # The deployment's per-model chains (`chain_for`), from the trusted host only (hosts/wiring.py): a managed choice of one of
        # these models runs with its own chain, not the spec's; None or empty here, the spec's fallbacks as before
        self._model_chains = MappingProxyType(dict(_model_chains or {}))
        self._woocommerce = _woocommerce
        self._retrieval = _retrieval
        self._knowledge = _knowledge
        self._conditional_approval_defaults = MappingProxyType(dict(_conditional_approval_defaults or {}))
        if self._tasks is not None:
            self._tasks.execution.defaults = self._conditional_approval_defaults
        self._fence = fence
        self._admission_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._secrets = secrets
        self._ceiling = ceiling
        self._client_deps = client_deps
        self._http_client = http_client
        self._observer = observer
        if _owned_writes is not None and artifacts is None:
            raise TypeError("owned artifact writes require the artifact store they write to")
        # The trusted host's owned write port (intent before bytes, exact write in the workspace writer).
        self._spill = (
            None if artifacts is None or fence is None
            else ArtifactSpill(store=artifacts, units=units, fence=fence, writes=_owned_writes)
        )
        self._audit = None if fence is None else FencedAudit(units=units, fence=fence)
        self._approvals = None if fence is None else FencedApproval(
            units=units, fence=fence, **({} if clock is None else {"clock": clock}),
        )
        self._citations = None if fence is None else FencedCitations(units=units, fence=fence)
        self._volatile = volatile
        self._clock = clock
        self._status_block = status_block
        # 04.71 / brain-growth4.5: trusted, opt-in binding only. No client is
        # activated by this setting's existence; 04.73 owns enablement.
        self._compaction_window = _compaction_window
        self._catalog: Mapping[str, str] = MappingProxyType(dict(catalog or {}))
        self._client_root = client_root
        self._scope = Scope(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT)
        self._capability_tables = MappingProxyType({key: MappingProxyType(dict(value))
                                                   for key,value in (capability_tables or {}).items()})
        self._built: dict[int, _Built] = {}
        self._surfaces: dict[str, _Surface] = {}

    @property
    def core_release(self) -> str:
        """The installed agentogami's version, which `register` writes on the snapshot (runtime's `core_release`)."""
        return _CORE_RELEASE

    def validate(self, spec: AgentSpec) -> ValidationReport:
        """Every refusal of `spec` on this deployment. No database/network/model.

        04.20 additionally checks declared source bytes at the explicit trusted
        roots. Async register/assemble offload that bounded filesystem work.
        Standalone compose.validate remains the conservative static check.
        """
        if not isinstance(spec, AgentSpec):
            raise TypeError("validate takes an AgentSpec")
        if self._kept_queries is not None and not self._kept_queries.check(spec.tools.modules):
            return ValidationReport(environment=self._deploy.environment, profile=spec.profile, refusals=(Refusal(
                rule='kept-query-source', where='tools.modules', message='Fixed query source changed.'),))
        report = validate(spec, self._deploy, catalog=self._catalog, execution=self._execution,
                          act_requirements=self._act_requirements, _client_root=self._client_root)
        return self._verified_skill_report(spec, report)

    def validate_build(self, spec: AgentSpec) -> ValidationReport:
        """`validate`, then the check the build runs on each capability's own parts (`build_parts`, the same function,
        in its design-time mode), so the design paths (the designer's batches, the build card, the Composition check) refuse
        before any card what the build would refuse for a reason knowable now: a capability's tool this host cannot run.
        Nothing is registered or run, and the build keeps its own check. A spec with tasks is left to the build: its
        assembly binds another execution (`_task_execution_binding`), which only the run has."""
        report = self.validate(spec)
        if not report.ok or not spec.capabilities or "tasks" in spec.capabilities:
            return report
        _, _, checked = _checked(spec, self._deploy, catalog=self._catalog, execution=self._execution,
                                 act_requirements=self._act_requirements, _client_root=self._client_root)
        try:
            build_parts(checked, spec=spec, deploy=self._deploy, models={}, secrets=self._secrets,
                        root=self._client_root, execution=self._execution, _dry=True)
        except SpecRejected as refused:
            found = refused.report.get("refusals") if isinstance(refused.report, dict) else None
            refusals = tuple(Refusal.model_validate(item) if isinstance(item, dict)
                             else Refusal(rule="capabilities", where="capabilities", message=str(item))
                             for item in (found or ["a capability cannot be built on this deployment"]))
            return report.model_copy(update={"refusals": (*report.refusals, *refusals)})
        return report

    def _verified_skill_report(self, spec, report, *, snapshots=None):
        if not spec.skills:
            return report
        root = self._client_root
        if self._skill_root_for is not None:
            found = self._skill_root_for(spec)
            if found is False:       # the host refuses every pin of this spec: nothing is read, here or at the client root
                refused = {str(index): {"status": "unverified",
                                        "diagnostic": "Skill source unavailable or unsafe; no pin proposal"}
                           for index, _ in enumerate(spec.skills)}
                return verified_skill_report(report, refused)
            root = self._client_root if found is None else found
        reviews = review_skill_pins(spec, root=root, env=self._deploy.environment,
                                   secrets=self._secrets, _snapshots=snapshots)
        return verified_skill_report(report, reviews)

    async def register(self, spec: AgentSpec) -> SpecRef:
        """Checks `spec` on the deploy file and writes its snapshot once per hash, and its policy revision
        once per policy content, in one unit (see the module docstring)."""
        if not isinstance(spec, AgentSpec):
            raise TypeError("register takes an AgentSpec")
        # Hashing bounded source bytes runs off the server loop.
        verdict = await asyncio.to_thread(self.validate, spec) if spec.skills else self.validate(spec)
        if not verdict.ok:
            raise SpecRejected(verdict.as_report())
        bindings = collect_bindings(spec.tools.modules, _client_root=self._client_root)
        collect_volatile(spec.tools.modules, given=self._volatile, _client_root=self._client_root)
        digest = spec_hash(spec)
        report = {
            "profile": spec.profile.value,
            "roles": {role: model.model for role, model in spec.models.items()},
            "tools": [
                {"name": b.spec.name, "version": b.spec.version, "effect": b.spec.effect.value} for b in bindings
            ],
            "refusals": [],
        }
        if verdict.skill_pins:
            report["skill_pins"] = list(verdict.skill_pins)
        
        # (index_elements=...)`): the row is written once, and a second register leaves it untouched.
        row = pg_insert(spec_snapshots).values(
            client_id=self._client_id,
            tenant_id=CLIENT_WIDE_TENANT,
            spec_hash=digest,
            spec=spec.model_dump(mode="json"),
            report=report,
            core_release=_CORE_RELEASE,
        )
        async with self._units(self._scope) as uow:
            await uow.session.execute(row.on_conflict_do_nothing(index_elements=["client_id", "spec_hash"]))
            # The policy's revision is written in this unit, after the snapshot (02.81): both rows land or
            # neither does. `effective_at` is the unit's database `now()`, which is the snapshot's own
            # `created_at`; the `author` is the spec's name and version, `PolicyRevision.author`'s text.
            now = (await uow.session.execute(select(func.now()))).scalar_one()
            await record_revision(
                uow, self._client_id, spec.policy, author=f"{spec.name}@{spec.version}", effective_at=now
            )
        return SpecRef(client_id=self._client_id, name=spec.name, version=spec.version, spec_hash=digest)

    def _log_source_problem(self, spec_ref: SpecRef, modules) -> None:
        """Name, in the operator's log, the generated module the source check refused and which check failed (a fixed
        phrase: no path, source text or exception text). The refusal itself stays the fixed sentence."""
        reader = getattr(self._kept_queries, 'source_problem', None)
        problem = reader(modules) if callable(reader) else None
        module, reason = problem if problem is not None else ('(not named by this check)', 'the source check refused it')
        logger.warning("client %s: spec %s@%s refused: generated module %s does not check: %s",
                       spec_ref.client_id, spec_ref.name, spec_ref.version, module, reason)

    async def assemble(self, spec_ref: SpecRef) -> AssembledAgent:
        """The agent of the snapshot `spec_ref` pins (see the module docstring)."""
        spec = await self._snapshot(spec_ref)
        if self._kept_queries is not None and not self._kept_queries.check(spec.tools.modules):
            self._log_source_problem(spec_ref, spec.tools.modules)
            raise SpecRejected({'refusals': ['fixed query source changed']})
        roles, verdict, capabilities = _checked(spec, self._deploy, catalog=self._catalog, execution=self._execution,
                                               act_requirements=self._act_requirements, _client_root=self._client_root)
        snapshots = []
        if spec.skills:
            # EVERY assembly reads and verifies the source again, before models,
            # secrets or capabilities are built. The snapshot's hash is no cache.
            verdict = await asyncio.to_thread(self._verified_skill_report, spec, verdict, snapshots=snapshots)
        if not verdict.ok:
            raise SpecRejected(verdict.as_report())
        # The operator's route, then the owner's model choice over it (the account's own brain model swaps only the head of `main`, so
        # the operator's fallbacks stay behind it); both apply to a spec this deploy file accepts: a refused spec is refused by name first.
        route = None if self._route_for is None else await self._route_for(spec_ref)
        if route:
            roles = self._routed_roles(spec, roles, route)
        choice = None if self._model_choice_for is None else await self._model_choice_for(spec_ref)
        if choice is not None:
            roles = self._chosen_roles(spec, roles, choice)
        if "delegation" in capabilities and self._delegate_for is None:
            raise SpecRejected({"refusals": ["delegation requires trusted pinned host assembly"]})
        search_config = capabilities.get("deep_search")
        if (search_config is not None and getattr(search_config.config, "allowed_specs", ())
                and self._deep_search_for is None):
            raise SpecRejected({"refusals": ["deep search requires trusted pinned host assembly"]})
        if capabilities and self._client_root is None:
            raise SpecRejected({"refusals": ["enabled capabilities require an explicit client package root"]})
        memory_enabled = shipped_memory(capabilities.get("memory"))
        if memory_enabled and self._memory is None:
            raise SpecRejected({"refusals": ["memory requires trusted host product bindings"]})
        client_deps = self._memory._client_binding(self._client_deps) if memory_enabled else self._client_deps
        # The client's `@volatile` function, or the composer's own: refused before any key is resolved (02.02b).
        volatile = collect_volatile(spec.tools.modules, given=self._volatile, _client_root=self._client_root)
        # The person's memory index is the last system part of each request (`tail._with_memory`),
        # frozen between the person's memory writes and never stored, no longer a layer-7 statement: the memory capability's index, or the
        # memory host's own binding's (`hosts/memory.MemoryHost.index`, marked `memory_index`), which carries it as its volatile
        memory_index = self._memory.index if memory_enabled else None
        host_volatile = self._client_deps._volatile if isinstance(self._client_deps, _ClientDepsBinding) else None
        if host_volatile is not None and getattr(host_volatile, "memory_index", False):
            memory_index, host_volatile = memory_index or host_volatile, None
        if host_volatile is not None:
            client_volatile = volatile

            async def volatile(identity, messages):
                client_text = None if client_volatile is None else await client_volatile(identity, messages)
                # Recheck host memory authority after the client callback can change it.
                host_text = await host_volatile(identity, messages)
                # As typed sections (`context/volatile.Section`); plain text is one section each, a wrong type a TypeError
                return [*sections_of(client_text, name="client"), *sections_of(host_text, name="host")] or None

        library = _library_card(self._retrieval, spec, capabilities, self._catalog)
        if library is not None:
            # A built agent with knowledge search is shown the map of its library in layer 7, after the history, on every
            # request: per-request text, so a document added changes neither the spec, its hash nor the cached prefix.
            before_library = volatile

            async def volatile(identity, messages):
                previous = None if before_library is None else await before_library(identity, messages)
                card = await library(identity)
                return [*sections_of(previous, name="client"), *sections_of(card, name="library")] or None

        # The pinned documents of a built agent, as the last static instruction part of each request (`context/tail.py`)
        pinned = _pinned_block(self._retrieval, spec, capabilities, self._catalog)
        if pinned is None and getattr(getattr(capabilities.get("retrieval"), "config", None), "search", None) is False:
            # An agent with no knowledge tools whose documents this host cannot place would have neither: refused, fail closed
            raise SpecRejected({"refusals": ["retrieval: the agent carries its documents whole and searches nothing, and this host "
                                             "cannot place them in its prompt"]})
        compaction_window, status_block = self._compaction_window, self._status_block
        if compaction_window is not None:
            if (not status_block or "summarizer" not in roles
                    or isinstance(compaction_window, bool)
                    or not isinstance(compaction_window, int) or compaction_window <= 0):
                raise SpecRejected({"refusals": ["compaction requires the status block and a governed summarizer"]})
        elif "summarizer" in roles:
            # (3), H3-01 / A2-08: a spec that declares the governed summarizer role (the brain's agent.yaml;
            # design section 12.2's `summarizer` row) compacts at its main model's window, with the status block 04.71
            # requires, whatever other specs this composer assembles (the brain's designed agents have none).
            compaction_window = roles[MAIN_ROLE].model.window
            # W11a review: the status block (time, cost, requests and tool calls left) is the resident brain's (profile
            # `operator`). A designed agent compacts without it: its model, a customer's too, is not shown the cost left
            # (design section 10.1 L991 keeps the block optional; compose's own setting stands).
            status_block = status_block or spec.profile.value == "operator"

        keys: dict[str, Secret | None] = {}
        absent: dict[str, SecretUnavailable] = {}   # the providers whose key is missing, and why: a chain goes past such a link
        models: dict[str, GovernedModel | GovernedEmbedder] = {}
        for role, found in roles.items():
            if role == MAIN_ROLE and choice is not None and choice.billing_mode != "managed":
                with _thinking_refused(f"model role {role}", owners=True):
                    models[role] = self._own_model(role, found, spec.models[role].max_output_tokens, choice)
                continue
            if role == "embedding":
                # 04.83 / this role is a typed gateway handle, never a
                # chat model or raw client. The deployment still owns its key,
                # endpoint, window and input prices; no provider is inferred.
                models[role] = build_embedder(await self._provider_model(found, keys),
                    budget=self._budget, units=self._units, prices=_prices(found), http_client=self._http_client,
                    dimensions_supported=found.model.embedding_dimensions_supported)
                if self._reranker is not None:
                    # The operator's own model server: no price per call. It orders a search's passages, and never fails one.
                    models[role].reranker = GovernedReranker(self._reranker, budget=self._budget, units=self._units,
                        prices=RerankPrices(currency=found.model.prices.currency), http_client=self._http_client,
                        fallback_on_timeout=True)
                continue
            fallbacks = []
            for fallback in found.fallbacks:
                fallback_prices = _prices(fallback)
                fallbacks.append(Fallback(
                    await self._provider_model(fallback, keys, role, absent),
                    bound=request_bound(fallback_prices, fallback.max_output_tokens),
                    cost=usage_cost(fallback_prices),
                ))
            prices = _prices(found)
            if found.max_output_tokens != spec.models[role].max_output_tokens:
                # Round 17c: the resident brain asks for more than its model row allows; the reserve every request is admitted and sent
                # with is the row's (validation._uses). Said once at compose, where the limits are composed.
                logger.info("model role %s of %s asks max_output_tokens %d; %s allows %d, so the effective output reserve is %d",
                            role, spec.name, spec.models[role].max_output_tokens, found.model_name, found.model.max_output,
                            found.max_output_tokens)
            provider_model = await self._provider_model(found, keys, role, absent)
            if provider_model.api_key is None and all(link.provider.api_key is None for link in fallbacks):
                raise absent[found.provider_name]   # no link of the role has a key: refused as before, naming the first link's
            for link in (provider_model, *(fallback.provider for fallback in fallbacks)):
                if link.api_key is None:
                    logger.warning("model role %s of %s: %s has no key, so the role starts on the next model of its chain",
                                   role, spec.name, link.model_name)
            if role == MAIN_ROLE and choice is not None and choice.tune:
                provider_model = self._tuned(provider_model, choice)
            # A level the chain cannot take, before anything is sent; the owner's when their choice tuned the main model
            with _thinking_refused(f"model role {role}", owners=role == MAIN_ROLE and choice is not None and choice.tune):
                models[role] = build_model(
                    role,
                    provider_model,
                    budget=self._budget,
                    units=self._units,
                    bound=request_bound(prices, found.max_output_tokens),
                    cost=usage_cost(prices),
                    fallbacks=fallbacks,
                    http_client=self._http_client,
                    routed_transport=self._routed_transport,
                    routed_client=self._routed_client,
                    first_token_s=_first_token_s(spec, provider_model.thinking),
                )

        registry = ToolRegistry()
        triggers = (self._triggers if "trg" in capabilities and self._catalog.get("trg")
                    == "agentogami.capabilities.trg.descriptor:descriptor" else None)
        if "trg" in capabilities and triggers is None:
            raise SpecRejected({"refusals": ["triggers require trusted creator authority and mutation checks"]})
        task_preflight = (self._tasks if "tasks" in capabilities and self._catalog.get("tasks")
                          == "agentogami.capabilities.tasks.descriptor:descriptor" else None)
        task_defaults = self._conditional_approval_defaults if task_preflight is not None else {}
        approval_defaults = dict(task_defaults)
        execution = self._execution
        if task_preflight is not None:
            # One registry/default binding per SpecRef; assembling another agent
            # must never replace a live execution's authority reader.
            from copy import copy
            task_preflight = copy(task_preflight)
            task_preflight.execution = copy(task_preflight.execution)
            task_preflight.execution.registry = registry
            task_preflight.execution.defaults = approval_defaults
            # 04.24: exact script bytes from the SAME pin read, never a host mount
            # or post-verification pathname reread. This host service is already
            # copied per SpecRef, like its registry and approval-default binding.
            task_preflight.execution.skill_files = {path:data for snapshot in snapshots
                for path,data in snapshot[2]}
            if self._task_execution_binding is not None:
                execution = self._task_execution_binding(task_preflight.execution)
        # 04.88/this private host opt-in belongs only to compositions
        # with actual task authority. A taskless customer's kept READs bind
        # independently below and receive no SQL exploration declaration.
        sql_tools = (None if self._sql_tools is None or task_preflight is None else self._sql_tools.bind(
            task_preflight.execution, fence=self._fence))
        if task_preflight is not None:
            task_preflight.execution._sql_tools = sql_tools
        memory_writes = frozenset({"memory_write", "memory_edit"}) if "memory" in capabilities else frozenset()
        # 04.65/reuse the EXISTING trusted host reviewer-default port.
        # A memory-only composition has no task preflight; that must not drop
        # its tenant-folder asks. Defaults confer nothing on undeclared tools.
        approval_defaults.update({name: self._conditional_approval_defaults[name]
            for name in memory_writes if name in self._conditional_approval_defaults})
        verification = (self._verification if "ver" in capabilities and self._catalog.get("ver")
                        == "agentogami.capabilities.ver.descriptor:descriptor" else None)
        if "ver" in capabilities and verification is None:
            raise SpecRejected({"refusals": ["verification requires the registered host evidence reader"]})
        # Both READ bindings and quality source readers belong to this exact
        # assembled SpecRef. No process-wide kept-query registry is retained.
        module_bindings = tuple(collect_bindings(spec.tools.modules, _client_root=self._client_root)) + (
            () if sql_tools is None else sql_tools.bindings)
        kept_reads = None
        if self._kept_queries is not None:
            if hasattr(self._kept_queries,'bind_reader'):
                kept_reads = self._kept_queries.bind_reader(spec_ref,spec.tools.modules,module_bindings)
                module_bindings = kept_reads.bindings
            else:
                module_bindings = self._kept_queries.bind(spec_ref,spec.tools.modules,module_bindings)
        if self._http_recipes is not None:
            # W7a: a connector recipe's tools get their host body (the owner's stored key, one GET); without a binder
            # (a check, a test world) they stay inert and answer that nothing was sent
            module_bindings = self._http_recipes.bind(spec_ref, module_bindings)
        if self._custom_tools is not None:
            # W7b: a custom tool's body runs its code in its own process of the host; without a runner (a check) it stays
            # inert and answers that nothing ran
            module_bindings = self._custom_tools.bind(spec_ref, module_bindings)
        if self._left_out is not None:
            # D-895: a try's left-out tools keep their declaration and run nothing (left_out.py)
            module_bindings = self._left_out.modules(module_bindings)
        # WR1: a connector write's reviewer is the deployment policy's one
        # `connector.write` rule, handed to the trusted host-default port (04.41) for THIS SpecRef's connector writes only;
        # a customer-facing agent's requester never approves their own call. No rule: no default, so policy
        # denies the call (fail closed), and `write-without-reviewer` already refused the spec at validation.
        connector_writes = _connector_writes(module_bindings)
        # The writes a staff rule may approve by code: a connector recipe's and a custom tool's (and the email capability's
        # send, below), never an MCP server's (named only at discovery), a brain tool, a hand-off or any other
        # capability's. None in a self-test world, whose own stand-in decides (WR1).
        rule_tools = connector_writes if self._self_test_decisions is None else frozenset()
        # item C: an MCP server the client connected (a generated module of this spec, never the operator's own
        # binding). Its writes are named only at discovery, so they take the same one `connector.write` rule.
        client_servers = {name: declaration for name, declaration in client_mcp_servers(
            self._client_root, spec.tools.modules).items() if name in spec.mcp and name not in self._deploy.mcp}
        connector_writes = connector_writes | frozenset(
            mcp_prefixed_tool_name(server, raw) for server in client_servers
            for raw, entry in spec.mcp[server].allow.items() if entry.effect is not EffectClass.READ)
        # The actions the client himself lets through, by his declarations: in a self-test world too, where the host's check
        # (`_self_test_word`) sends them to the stand-in only. A self-test world without that check gets none.
        words = ({} if self._self_test_decisions is not None and self._self_test_word is None
                 else client_words(module_bindings, client_servers, spec.mcp, spec_ref))
        # The email capability's send is a connector write too: the same one rule, card per call and scope. Without
        # the host's binder the shipped descriptor refuses to build, so no unbound send is ever offered.
        email = (self._email.bind(spec) if self._email is not None and "email" in capabilities
                 and self._catalog.get("email") == "agentogami.capabilities.email.descriptor:descriptor" else None)
        if email is not None:
            connector_writes = connector_writes | {EMAIL_TOOL}
            if self._self_test_decisions is None:
                # A rule may approve the built agent's email too; the capability's own guards run before (`email.prepare`)
                rule_tools = rule_tools | {EMAIL_TOOL}
        if connector_writes & set(spec.policy.approvals):
            # validation's write-without-reviewer names it at design time; never let another tool's rule decide a write
            raise SpecRejected({"refusals": ["a connector write has the name of another approval rule"]})
        connector_rule = spec.policy.approvals.get(CONNECTOR_WRITE_RULE) if connector_writes else None
        if connector_rule is not None:
            if spec.audience != "internal" and not connector_rule.reviewers.not_requester:
                connector_rule = connector_rule.model_copy(update={"reviewers": connector_rule.reviewers.model_copy(
                    update={"not_requester": True})})
            approval_defaults.update({name: connector_rule for name in connector_writes})
        woocommerce = (self._woocommerce if 'woocommerce' in capabilities and self._catalog.get("woocommerce")
                       == "agentogami.capabilities.woocommerce.descriptor:descriptor" else None)
        quality_bound = (self._quality is not None and 'quality' in capabilities and spec.audience == 'internal'
                         and self._catalog.get('quality') == 'agentogami.capabilities.quality.descriptor:descriptor')
        # 04.96: a Woo sample writer exists only for a SpecRef that binds quality, never for another
        # spec (designed target, candidate, customer audience) assembled in the same kernel.
        if quality_bound and woocommerce is not None and hasattr(woocommerce, 'bind_capture'):
            woocommerce = woocommerce.bind_capture(spec_ref, registry)
        quality = (self._quality.bind(registry, spec_ref,sql_tools=sql_tools,kept_reads=kept_reads,
                       woo=None if woocommerce is None or not hasattr(woocommerce, 'capture_reader')
                       else woocommerce.capture_reader()) if quality_bound else None)
        if 'quality' in capabilities and quality is None:
            raise SpecRejected({'refusals': ['quality authoring requires the internal host publication binding']})
        pr = (self._pr.bind(registry, spec_ref) if self._pr is not None and verification is not None
              and task_preflight is not None and "exec" in capabilities
              and self._catalog.get("exec") == "agentogami.capabilities.exec.descriptor:descriptor" else None)
        skills = (self._skills.bind(registry, spec_ref,
                    idempotency_window_s=spec.capabilities['tasks']['idempotency_window_s'])
                  if self._skills is not None and task_preflight is not None and 'exec' in capabilities
                  and self._catalog.get('exec') == 'agentogami.capabilities.exec.descriptor:descriptor' else None)
        def prepared_key(identity, prepared, tool):
            if verification is not None and tool.name == "verify_task":
                return verification.prepared_key(identity, prepared, tool)
            return None if task_preflight is None else task_preflight.prepared_key(identity, prepared, tool)
        if "tasks" in capabilities and task_preflight is None:
            raise SpecRejected({"refusals": ["tasks require trusted host preparation and mutation checks"]})
        if task_preflight is not None and compaction_window is not None and self._spill is None:
            if self._compaction_window is not None:
                raise SpecRejected({"refusals": ["task compaction requires the trusted workspace artifact store"]})
            # W6: a composition with no artifact store admits no run (the conformance check, `agentogami test`); the
            # spec's own compaction is not bound there. The production host always passes one (hosts/wiring.py).
            compaction_window, status_block = None, self._status_block
        parts = ({} if not capabilities else build_parts(
            capabilities, spec=spec, deploy=self._deploy, models=models, secrets=self._secrets,
            root=self._client_root,  # checked before resolving models/secrets
            execution=execution,
            task_artifacts=self._task_artifacts if task_preflight is not None else None,
            memory=self._memory if memory_enabled else None,
            woocommerce=woocommerce,
            retrieval=(self._retrieval if self._catalog.get("retrieval")
                == "agentogami.capabilities.retrieval.descriptor:descriptor" else None),
            verification=verification,
            quality=quality,
            knowledge_refs=None if quality is None else quality.knowledge_refs(),
            knowledge=(self._knowledge if self._catalog.get("knowledge")
                == "agentogami.capabilities.knowledge.descriptor:descriptor" else None),
            code_sandbox=_agent_bound(self._code_sandbox, spec) if "code_sandbox" in capabilities else None,
            email=email,
            pr=pr,
            skills=skills,
            stores={key: NamespaceStore(key, self._capability_tables.get(key, {}), units=self._units,
                                        fence=(task_preflight.mutation_fence(registry, task_defaults)
                                               if key == "tasks" else triggers.mutation_fence(registry)
                                               if key == "trg" else verification.mutation_fence(registry)
                                               if key == "ver" and verification is not None else quality.mutation_fence()
                                               if key == 'quality' and quality is not None else self._fence), authority=namespace_context,
                                        _fence_reads=(key in {"tasks", "trg", "ver", "quality"}))
                    for key in capabilities if key in CAPABILITY_SCHEMAS and self._fence is not None
                    and self._catalog.get(key) == f"agentogami.capabilities.{key}.descriptor:descriptor"},
        ))
        if self._left_out is not None:
            parts = self._left_out.parts(parts)
        # Certification retains the checked descriptor outputs. Intrinsic skill
        # parts below are assembled separately from the verified pinned snapshots.
        descriptor_parts = MappingProxyType(dict(parts))
        if spec.skills:
            if "skills" in parts:
                raise SpecRejected({"refusals": ["skills: duplicate capability contribution"]})
            parts["skills"] = build_skill_parts(
                tuple(snapshots), spec=spec, deploy=self._deploy,
                execution=execution, designer=spec_ref in self._designer_refs,
            )
            # The tools a pinned skill holds back until the conversation opens it (`on_demand.py`)
            gates = skill_gates(tuple(snapshots))
        else:
            gates = {}
        # Dispatch's `clock` and the `Budget`'s must be the same clock: `_time_up` derives why a run
        # with no time left stops, `deadline` or `active_time`, from dispatch's, in the order of the
        # fence's checks (the deadline first), so two clocks could name a different reason than
        # `Budget.admit` would. The host (`hosts/wiring.py:open_kernel`, 02.42) gives the composer, the
        # budget and runtime one clock; a composer given none leaves dispatch's default, the wall clock.
        # The spill (02.75): the store and the fence the host gave, and the main model's window, which one
        # step's results share 30% of. The before-call audit's unit (02.73): the units and that fence.
        kernel = KernelToolCapability(
            registry, observer=self._observer, policy=spec.policy, budget=self._budget, units=self._units,
            client_deps=client_deps, replay_lookup=ScopedOperationLookup(self._units),
            approvals=self._approvals,
            execution=execution,
            admission=None if self._fence is None else Admission(units=self._units, fence=self._fence,
                budget=self._budget, authority=self._authority, clock=self._clock or (lambda: datetime.now(timezone.utc)),
                locks=self._admission_locks, progress_resume=self._progress_resume,
                conditional_defaults=approval_defaults,
                _prepared_key=prepared_key,
                _execution_check=_execution_check(task_preflight, quality, lambda: kernel._namespace_capabilities),
                _self_test_decisions=self._self_test_decisions, _self_test_word=self._self_test_word,
                rule_tools=rule_tools, client_words=words, word_limited=self._word_limited,
                exact_approval_tools=(frozenset({"create_task", "revise_task", "set_auto_resume"})
                    if task_preflight is not None else frozenset()) | memory_writes
                    | (frozenset({"create_schedule"}) if triggers is not None else frozenset())
                    | (frozenset({"open_pr"}) if pr is not None else frozenset())
                    | (frozenset({"propose_skill"}) if skills is not None else frozenset())
                    # WR1: each connector write is the client's own card for that exact call, never a session grant
                    | connector_writes
                    # The set and fixture publications and the self-test ask nothing (the build approval authorizes them);
                    # a later version (option T, publish_quality_change) is the client's exact card, never a session grant.
                    | (frozenset({'approve_scaffold_tool', 'transition_quality_case', 'publish_quality_change'})
                       if quality is not None else frozenset())),
            held=HeldTools(gates) if gates else None,   # The request leaves them out, dispatch refuses them by name
            spill=self._spill, window=roles[MAIN_ROLE].model.window, audit=self._audit, citations=self._citations,
            **({} if self._clock is None else {"clock": self._clock}),
        )
        kernel._task_preflight = task_preflight
        kernel._conditional_approval_defaults = approval_defaults
        kernel._verification_preflight = verification
        kernel._pr_preflight = pr
        kernel._sql_tools = sql_tools
        kernel._skill_preflight = skills
        kernel._email_preflight = email     # The email's guards, before any card or rule (hosts/email.py `prepare`)
        tools = []
        contributed_toolsets = []
        sdk_capabilities = []
        capability_of: dict[str, str] = {}
        polling: set[str] = set()
        executing: set[str] = set()
        untrusted: set[str] = set()
        fixtures: list[object] = []
        callbacks: dict[str, Callable[..., Any]] = {}
        for server_id, configured in spec.mcp.items():
            declaration = client_servers.get(server_id)
            if declaration is not None:
                # item C: the client's own server. Its URL and the NAME of its key come from the generated module
                # (a pinned, owner-checked declaration); the key is read from the owner's custody at each request, and the
                # server is reached only through the guarded client.
                if self._client_mcp is None or kernel.admission is None:
                    raise SpecRejected({"refusals": ["a connected MCP server requires the host's custody binding and governed admission"]})
                if declaration["owner"]["client_id"] != spec_ref.client_id:
                    raise SpecRejected({"refusals": [f"mcp.{server_id}.owner: an MCP server of another client "
                                                     "cannot be part of this agent"]})
                if not self._client_mcp.admits_spec(spec, declaration):
                    # the module is a file anyone could name in their own spec: it must belong to this spec's owner
                    raise SpecRejected({"refusals": [f"mcp.{server_id}.owner: an MCP server of another account "
                                                     "cannot be part of this agent"]})
                if self._left_out is not None and server_id in self._left_out.servers:
                    module_bindings += self._left_out.server(server_id, configured.allow)   # Never contacted (D-895)
                    continue
                binding = client_binding(declaration)
                bound = self._client_mcp.bind(declaration)
            else:
                binding = self._deploy.mcp.get(server_id)
                bound = None
            if binding is None or kernel.admission is None:
                raise SpecRejected({"refusals": ["MCP requires its deployment binding and governed admission"]})
            from agentogami.adapters.mcp.schema import mcp_prefixed_tool_name as prefixed
            entries = {prefixed(server_id, raw): entry for raw, entry in configured.allow.items()}
            mcp_tools = await build_toolset(binding, server_id=server_id, allow=configured.allow,
                secrets=self._secrets if bound is None else bound.secrets, guard=None if bound is None else bound.guard,
                stand_in=None if bound is None else bound.stand_in(server_id, configured.allow),
                principal_check=None if bound is None else bound.principal_check,
                dispatch_check=functools.partial(outbound_arguments, kernel.ledger, entries))
            contributed_toolsets.append(mcp_tools)
            for declaration_spec in register_mcp_tools(registry, {server_id: configured}, toolsets={server_id: mcp_tools},
                                                        client_servers=frozenset(client_servers) & {server_id},
                                                        **({"through": frozenset(words)} if words else {})):
                kernel._mcp_tools[declaration_spec.name] = mcp_tools
                untrusted.add(declaration_spec.name)
                callbacks[declaration_spec.name] = mcp_tools.call_tool if bound is None else bound.callback(mcp_tools)
                if bound is not None and declaration_spec.effect is not EffectClass.READ:
                    from agentogami.client_mcp import McpWriteFixture
                    fixtures.append(McpWriteFixture(declaration_spec, callbacks[declaration_spec.name]))
            fixtures.extend(mcp_tools.fixtures)
        # A client module's tool (02.02 part a): its ToolSpec registered and its SDK tool in the one toolset `build_engine`
        # guards, in the modules' order. Pattern from agentogami tests/kernel/dispatch/census_a2_harness.py:building_with
        # (each ToolSpec registered with its function, the tools in a `FunctionToolset` handed to `build_engine`).
        for binding in module_bindings:
            made = sdk_tool(binding, client_deps=client_deps)
            fixtures.extend(binding.fixtures)
            callbacks[binding.spec.name] = binding.fn
            registry._register_sdk(binding.spec, made)
            tools.append(made)
            if binding.spec.polling:
                polling.add(binding.spec.name)
            if binding.spec.effect is EffectClass.EXECUTE:
                executing.add(binding.spec.name)
            if binding.spec.untrusted:
                untrusted.add(binding.spec.name)
        try:
            for capability_id, contribution in parts.items():
                fixtures.extend(contribution.fixtures)
                sdk_capabilities.extend(contribution.sdk_capabilities)
                # Ported from deepagents@4394bcd libs/deepagents/deepagents/graph.py:
                # _apply_custom_middleware (L205-245), with changes: core scaffolding is
                # never replaced, and every client processor precedes PairIntegrity.
                sdk_capabilities.extend(ProcessHistory(processor) for processor in contribution.processors)
                for binding in contribution.tools:
                    fixtures.extend(binding.fixtures)
                    callbacks[binding.spec.name] = binding.fn
                    made = sdk_tool(binding, client_deps=client_deps)
                    registry._register_sdk(binding.spec, made)
                    capability_of[binding.spec.name] = capability_id
                    tools.append(made)
                    if binding.spec.polling:
                        polling.add(binding.spec.name)
                    if binding.spec.effect is EffectClass.EXECUTE:
                        executing.add(binding.spec.name)
                    if binding.spec.untrusted:
                        untrusted.add(binding.spec.name)
                for binding in contribution.toolsets:
                    callbacks.update((tool.name, binding.toolset.call_tool) for tool in binding.specs)
                    # Reuse the existing callback-free supported toolset tree walk.
                    # Freeze original function intent before any SDK preparation.
                    originals = {}
                    for source in _toolsets(binding.toolset):
                        if isinstance(source, FunctionToolset):
                            for name, tool in source.tools.items():
                                original = originals.get(name)
                                # Filtering runs later with actual deps. Neither
                                # source order nor a hidden sibling may decide
                                # which function or scheduling intent is registered.
                                if original is not None:
                                    original_order = registry._original_order(original)
                                    tool_order = registry._original_order(tool)
                                    if (original_order != tool_order
                                            or (original_order and original.function is not tool.function)):
                                        raise ValueError("ambiguous original ordered tool")
                                originals[name] = tool
                    allowed = frozenset(tool.name for tool in binding.specs)
                    contributed_toolsets.append(FilteredToolset(binding.toolset, lambda ctx, tool, names=allowed: tool.name in names))
                    for declaration in binding.specs:
                        if declaration.name in originals:
                            registry._register_sdk(declaration, originals[declaration.name])
                        else:
                            registry.register(declaration, binding.toolset.call_tool)
                        capability_of[declaration.name] = capability_id
                        if declaration.polling:
                            polling.add(declaration.name)
                        if declaration.effect is EffectClass.EXECUTE:
                            executing.add(declaration.name)
                        if declaration.untrusted:
                            untrusted.add(declaration.name)
        except Exception:
            raise SpecRejected({"refusals": ["capabilities: invalid or duplicate contributed tool"]}) from None
        kernel._namespace_capabilities = MappingProxyType(dict(capability_of))
        # `read_artifact` (04.37): a composition that can spill can read a spilled result back, through dispatch like
        # any tool, from the store the spill writes to, its producing tool checked against this registry. Its name is
        # reserved, so no binding above holds it (`tools.gather_bindings`).
        if self._spill is not None and spec_ref not in self._web_child_refs:
            reader = read_artifact_tool(store=self._spill.store, units=self._units, registry=registry)
            registry._register_sdk(READ_ARTIFACT_SPEC, reader)
            tools.append(reader)
            untrusted.add(READ_ARTIFACT_SPEC.name)
            searcher = search_artifact_tool(store=self._spill.store, units=self._units, registry=registry)
            registry._register_sdk(SEARCH_ARTIFACT_SPEC, searcher)
            tools.append(searcher)
            untrusted.add(SEARCH_ARTIFACT_SPEC.name)
        delegated = (self._delegate_for(spec_ref, spec) if self._delegate_for is not None
                     else (*self._delegate(), ()) if self._delegate is not None else None)
        if self._left_out is not None:
            delegated = self._left_out.delegate(delegated, functools.partial(sdk_tool, client_deps=client_deps))
        if delegated is None and "delegation" in spec.capabilities:
            # W11c: a host's binding answers only for the parents it pinned (design 10.4: delegation needs the host's
            # pinned assembly); a delegating spec it did not pin is refused, never assembled without its children.
            raise SpecRejected({"refusals": ["delegation requires trusted pinned host assembly"]})
        if delegated is not None:
            declaration, delegate, delegate_fixtures = delegated
            if declaration.name != "delegate":
                raise SpecRejected({"refusals": ["invalid trusted delegate binding"]})
            registry._register_sdk(declaration, delegate)
            tools.append(delegate)
            callbacks[declaration.name] = delegate.function
            fixtures.extend(delegate_fixtures)
            if declaration.untrusted:
                untrusted.add(declaration.name)
        searched = (self._deep_search_for(spec_ref) if self._deep_search_for is not None
                    else (*self._deep_search(), ()) if self._deep_search is not None else None)
        if searched is not None:
            declaration, search, search_fixtures = searched
            if declaration.name != "deep_search" or declaration.effect is not EffectClass.WRITE_RECONCILABLE:
                raise SpecRejected({"refusals": ["invalid trusted deep-search binding"]})
            registry._register_sdk(declaration, search)
            tools.append(search)
            callbacks[declaration.name] = search.function
            capability_of[declaration.name] = "deep_search"
            fixtures.extend(search_fixtures)
            untrusted.add(declaration.name)
        if spec_ref in self._web_child_refs and (
                frozenset(tool.name for tool in registry.specs) != {"web_fetch", "web_search"}
                or any(tool.effect is not EffectClass.READ or capability_of.get(tool.name) != "web"
                       for tool in registry.specs)):
            raise SpecRejected({"refusals": ["deep-search child must contain only assembled web READ tools"]})
        if "write-fixtures" in load_profile(spec.profile).requires:
            findings = tuple(Refusal(rule="act-requirement", where=where, message=message, hint=hint)
                for where, message, hint in _fixture_findings(registry.specs, fixtures, callbacks))
            if findings:
                raise SpecRejected(verdict.model_copy(update={"refusals": findings}).as_report())
        designer = spec_ref in self._designer_refs   # The resident designer's request carries no built-agent blocks
        instructions = list(instruction_layers(spec.profile, spec.instructions, designer=designer))
        if capability_of and not designer:
            # reference agent_skill_tools.py:skill_search (341-350): name
            # the needed gated capability; never enable it from a recommendation.
            instructions.append("If recommend_work is offered and the original request requires one of its named "
                "Work capabilities, return that data output to explain the need. Judge capabilities, never message "
                "length. This ends the turn without starting Work. Only the person's explicit click authorizes "
                "a new Work request; a recommendation never grants permission or relaxes approvals.")
        if task_preflight is not None and not designer:
            instructions.append(LONG_TASK_INSTRUCTIONS)
        # The original three authority contributions stay byte-for-byte intact. Canonical
        # capability order is established by build_parts; each layer preserves declaration order.
        for layer in (3, 4):
            # The designer's request leaves out the web capability's block, which was written for built agents (the designer keeps
            # its web tools; their own descriptions say when to use them)
            instructions.extend(item.text for capability_id, contribution in parts.items()
                                if not (designer and capability_id == "web")
                                for item in contribution.instructions if item.layer == layer)
            if layer == 3:
                instructions.extend(mcp_guidance(spec))   # A connected server's block, the last of layer 3
        if spec.answer_signals and not designer:
            # Last, so the line it asks for ends each answer; with the client's tags as a fact, when it has some
            instructions.append(answer_signal_instructions(spec.conversation_tags))
        status = budget_status(self._budget, self._units, block=status_block)
        task_brief = None
        if task_preflight is not None:
            async def task_brief(deps):
                # PLAN.md is re-shown after a compaction only (W6 review): an unprojected request carries it. 
                # from a conversation's first summary on (it has a stored projection), on every request, so the brief states
                # the plan again when it changes (the brief's version holds the plan's hash, context/tasks.py)
                shown = compaction_window is not None and self._spill is not None and (
                    pending_projection.get() is not None or await ProjectionStore(self._units).exists(deps.identity))
                return await task_preflight.task_brief(deps, artifacts=self._spill.store if shown else None)
        if compaction_window is not None:
            status = with_protected(status, self._units, window=compaction_window, task_brief=task_brief)
        elif task_brief is not None:
            status = with_task_brief(status, task_brief)
        context_processor = (None if compaction_window is None else _bind_compaction(
            models["summarizer"], units=self._units, window=compaction_window,
            clock=self._clock or (lambda: datetime.now(timezone.utc)),
            before_summary=None if task_preflight is None else task_preflight.task_brief,
            output_limit=roles["summarizer"].max_output_tokens))
        # The tools whose text result the model may place in its reply (`ToolSpec.reply`), for the output check and the run end
        reply_tools = tuple(sorted(tool.name for tool in registry.specs if tool.reply))
        try:
            engine = build_engine(
                unlisted=self._designer_unlisted if spec_ref in self._designer_refs else frozenset(),
                reply_tools=frozenset(reply_tools),
                name=spec.name,
                model=models[MAIN_ROLE],
                kernel=kernel,
                instructions=instructions,
                toolsets=[*([FunctionToolset(tools)] if tools else []), *contributed_toolsets],
                capabilities=sdk_capabilities,
                volatile=volatile,
                untrusted=untrusted,
                status=status,
                # C1:
                # a built agent's reply language is set per turn by the runtime, as layer 7 of each request (after the
                # history, on a copy, never stored: the cache prefix is unchanged). The tail's own port, not a wrapper of
                # `volatile` and not `Composer(volatile=...)` (a spec that declares its own volatile function refuses
                # that): an agent with no client function has no volatile, so its history is not copied for this. Which
                # agents: the profile (`reply_language.applies_to`: assist and act, the only ones a built agent can have);
                # the brain (operator) is left out.
                reply_language=reply_language_directive if reply_language_applies(spec) else None,
                # A built agent is told today's date in layer 7 (after the history, never stored), so a new day
                # moves no byte of the stable prefix; the brain is not (context/today.py).
                today=(None if not (self._dated and today_applies(spec)) else
                       (lambda clock=self._clock or (lambda: datetime.now(timezone.utc)): today_line(clock()))),
                context_processor=context_processor,
                work_tools=tuple((tool, capability_of[tool.name]) for tool in registry.specs
                                 if tool.name in capability_of),
                text_only_sessions=self._text_only_sessions,
                # A customer agent's visitors never get the card, so none of its sessions (the self-test, the Studio
                # try-out) is offered it; an internal agent (staff, the brain) keeps 's rule
                questions_off=spec.audience != "internal",
                pinned=pinned,
                record_in_view=None if self._citations is None else self._citations.write_in_view,
                memory=memory_index,
                # A built agent is told who it answers, the team or the public, after the cached system parts (context/asker.py)
                asker=(None if self._asked_by_team is None or not today_applies(spec) else
                       (lambda identity, read=self._asked_by_team: asker_line(read(identity.principal)))),
                output=spec.output,
                trim_on_return=spec.trim_on_return,
            )
        except Exception:
            if not parts:
                raise
            # Ordering hooks and SDK constructors are descriptor code too. Never echo their
            # exceptions (which may contain secret/config text) through a host/check report.
            raise SpecRejected({"refusals": ["capabilities: invalid or conflicting SDK composition"]}) from None
        declarations = registry.specs
        try:
            authority = tuple(_tool_authority(tool) for tool in declarations)
        except Exception:
            raise SpecRejected({"refusals": ["capabilities: invalid assembled tool declaration"]}) from None
        previous = self._surfaces.get(spec_ref.spec_hash)
        if previous is not None and (previous.ref != spec_ref or previous.authority != authority
                                     or dict(previous.capability_of) != capability_of):
            raise SpecRejected({"refusals": ["capabilities: assembled tool authority changed for the pinned spec"]})
        # Publish only after every part and the final SDK composition have passed. The host's
        # ceiling reads this same complete map, breaking the assembly/ceiling construction cycle.
        surface = _Surface(spec_ref, registry, declarations,
            MappingProxyType(dict(capability_of)), authority, tuple(fixtures), MappingProxyType(callbacks),
            module_bindings, descriptor_parts,
            frozenset() if kernel.admission is None else kernel.admission.exact_approval_tools)
        self._remember(engine, kernel, models[MAIN_ROLE], frozenset(polling), surface=surface,
                       skill_pins=verdict.skill_pins, executing=frozenset(executing))
        self._surfaces[spec_ref.spec_hash] = surface
        try:
            ceiling = await self._ceiling(spec)
        except BaseException:
            if previous is None:
                self._surfaces.pop(spec_ref.spec_hash, None)
            else:
                self._surfaces[spec_ref.spec_hash] = previous
            raise
        return AssembledAgent(
            spec_hash=spec_ref.spec_hash,
            profile=spec.profile,
            ceiling=ceiling,
            sdk_version=_SDK_VERSION,
            engine=engine,
            answer_signals=spec.answer_signals and not designer,
            reply_tools=reply_tools,
            # Runtime keeps a signal's topic only when it is one of these ids
            conversation_tags=tuple(tag.id for tag in spec.conversation_tags) if spec.answer_signals and not designer else (),
            output=spec.output,
        )

    def _assembled_surface(self, spec_ref: SpecRef, *, engine: object | None = None) -> _Surface:
        """The completed surface owned by this engine, or the latest host assembly.

        It is unavailable before assembly and refuses another reference or a changed registry;
        it is neither a public contract nor a second tool lookup registry.
        """
        built = None if engine is None else self._entry(engine)
        surface = self._surfaces.get(spec_ref.spec_hash) if built is None else built.surface
        try:
            matched = (surface is not None and surface.ref == spec_ref and surface.registry.specs == surface.tools
                       and (built is None or built.kernel.registry is surface.registry)
                       and tuple(_tool_authority(tool) for tool in surface.tools) == surface.authority)
        except Exception:
            matched = False
        if not matched or surface is None:
            raise SpecRejected({"refusals": ["assembled tool authority is unavailable or mismatched"]})
        return surface

    def _assembled_tools(self, spec_ref: SpecRef, *, engine: object | None = None) -> tuple[tuple[ToolSpec, ...], Mapping[str, str]]:
        """Complete immutable tools/ownership from the selected checked assembly."""
        surface = self._assembled_surface(spec_ref, engine=engine)
        return surface.tools, surface.capability_of

    def _assembled_fixtures(self, spec_ref: SpecRef, *, engine: object | None = None):
        """03.14: declarations retained from this checked build, never a second import."""
        surface = self._assembled_surface(spec_ref, engine=engine)
        return surface.fixtures, surface.callbacks

    def recovery_binding(self, spec_ref, run, operation, deps):
        from agentogami.kernel.compose.recovery import recovery_binding
        return recovery_binding(self, spec_ref, run, operation, deps)

    async def verification_status(self, uow, run):
        """04.90: consume only the retained, host-registered capability reader."""
        from agentogami.contracts import VerificationStatus
        if self._verification is None:
            return VerificationStatus.NOT_REQUESTED
        ref = await self.resolve_run_spec(uow, run.client_id, run.spec_hash)
        if ref.spec_hash not in self._surfaces:
            await self.assemble(ref)
        parts = self._assembled_surface(ref).parts.get("ver")
        if parts is None:
            return VerificationStatus.NOT_REQUESTED
        if parts.verifier is not self._verification:
            raise GovernanceBypass("verification reader differs from the registered host identity")
        return await self._verification.read(uow, run)

    async def continuation_note(self, spec_ref, uow, source, target):
        """03.17: a system note, never a replacement tool return."""
        from agentogami.kernel.compose.continuation import continuation_note
        return await continuation_note(self, spec_ref, uow, source, target)

    async def approval_binding(
        self, spec_ref: SpecRef, principal: Principal, operation: Operation, call: ToolCallPart,
        *, refusal_only: bool = False,
    ) -> bool:
        """03.05 internal port, using the actual assembled registry and 03.02's fidelity seam.

        No tool body or resource/precondition resolver runs. Assembly is repeated rather than
        retaining a second registry; this also covers contributed SDK toolsets (04.03).
        Native tools keep their flat arguments; SDK typed kwargs are validated through the
        registered declared schema, preserving defaults, aliases and computed-field fidelity.
        """
        assembled = await self.assemble(spec_ref)
        spec = self._entry(assembled.engine).kernel.registry.resolve(operation.tool)
        if (call.tool_name != operation.tool or call.tool_call_id != operation.tool_call_id):
            return False
        if not refusal_only and (spec is None or spec.version != operation.tool_version
                                  or spec.effect is not operation.effect):
            return False
        stored = operation.model_dump(mode="json")
        raw = call.args_as_dict()
        exact = canonical_json(canonical_args(raw)) == canonical_json(stored["args"])
        # A boot-superseded call can only become ToolDenied. Its persisted digest,
        # principal, call/index and canonical arguments remain bound, even when
        # the old callable/schema is no longer installed. No admission uses this.
        if refusal_only and exact:
            pass
        elif spec is None:
            return False
        elif exact:
            declared = _DeclaredArguments.for_model(spec.input_model)
            declared.validate(raw, stored["args"])
        else:
            declared = _DeclaredArguments.for_model(spec.input_model)
            typed = declared.actual.validate_python(raw, by_alias=True, by_name=True)
            kwargs = {name: getattr(typed, name) for name in type(typed).model_fields}
            kwargs.update(typed.model_extra or {})
            if canonical_json(canonical_args(kwargs)) != canonical_json(stored["args"]):
                return False
            declared.validate(kwargs, stored["args"])
        return (operation.op_id == op_id_for((operation.run_id, operation.tool_call_id))
                and operation.digest == action_digest(
                    principal, tool=operation.tool, version=operation.tool_version, args=stored["args"],
                    resource=operation.resource_key, preconditions=stored["preconditions"],
                ))

    def check(self, engine: object) -> None:
        """Runtime's `AgentCheck` (see the module docstring): `None` when `engine` is an agent this composer
        assembled and still holds, by identity, the kernel capability first, the recovery check, the pair-integrity
        validator right before the request tail, the tail right before the tool exposure, the exposure right before
        the model guard, the guard last and the governed model it was built with; `GovernanceBypass` otherwise (a
        run start that skips the governed path), carrying every refusal, joined by `; `."""
        built = self._entry(engine)
        # Compare this assembly with its own retained declarations. Fresh builds
        # may legitimately create new closures; replacement within an existing
        # checked registry must not change conditional approval authority.
        try:
            self._assembled_surface(built.surface.ref, engine=engine)
        except SpecRejected:
            raise GovernanceBypass("assembled tool authority changed") from None
        refusals = check_engine(
            engine,  # type: ignore[arg-type]
            built.kernel, built.recovery, built.pairs, built.tail, built.exposure, built.guard, built.model,
            context_processor=built.context_processor,
        )
        if refusals:
            raise GovernanceBypass("; ".join(refusals))

    async def _render_attachments(self, engine, run, refs):
        """04.39: actual model window; only runtime's first real user checkpoint."""
        from agentogami.kernel.dispatch.attachments import attachment_texts
        from agentogami.kernel.dispatch.attachment_rendering import render_attachment_blocks
        if self._spill is None:
            raise GovernanceBypass("attachments require the artifact store")
        items = await attachment_texts(self._units, self._spill.store, run, refs)
        return render_attachment_blocks(items, self._entry(engine).kernel.window)

    def polling_tools(self, engine: object) -> frozenset[str]:
        """Runtime's `PollingTools` (see the module docstring): the names of `engine`'s tools that poll;
        `GovernanceBypass` for an engine this composer did not assemble."""
        return self._entry(engine).polling

    def execute_tools(self, engine: object) -> frozenset[str]:
        """Runtime's `ExecuteTools` (see the module docstring): the names of `engine`'s tools that execute code;
        `GovernanceBypass` for an engine this composer did not assemble."""
        return self._entry(engine).executing

    async def end_run(self, engine: object, run: object) -> None:
        """Runtime's `RunEnd` (see the module docstring): the kernel capability's `after_run` on `run`, the open
        `AgentRun` of `engine`, which drops the run's kept results and raises its kept refusal, if any.
        `GovernanceBypass` for an engine this composer did not assemble.

        The hook's context is the run's own, as far as `after_run` reads it: the run's ID, which keys the ledger,
        and its conversation ID (a kept response's JSON form); the SDK builds its own with a private function."""
        built = self._entry(engine)
        agent_run = cast("AgentRun[Any, Any]", run)
        ctx: RunContext[Any] = RunContext(
            deps=agent_run.ctx.deps.user_deps, model=built.model, usage=agent_run.ctx.state.usage,
            run_id=agent_run.run_id, conversation_id=agent_run.conversation_id,
        )
        await built.kernel.after_run(ctx, result=AgentRunResult(output=None))

    async def composition_report(self, spec_ref: SpecRef, *, client_root: Path | None = None) -> CompositionReport:
        """The `CompositionReport` of the agent `spec_ref` assembles, with the client scan of the folder
        `client_root` if given (see the module docstring)."""
        engine = (await self.assemble(spec_ref)).engine
        client = None if client_root is None else await asyncio.to_thread(scan_client, client_root)
        built = self._built[id(engine)]
        return composition_report(engine, built.kernel, client=client, skill_pins=built.skill_pins)  # type: ignore[arg-type]

    def evict(self, spec_ref: SpecRef) -> int:
        """item 10: forget what this composer holds IN MEMORY for `spec_ref`: its published tool
        surface and the remembered builds that carry it. Durable rows (the spec snapshot) are not touched: a snapshot
        is content-addressed and shared, and a later `assemble` of the same ref simply builds again. Returns how many
        entries were dropped. A caller still holding an engine keeps it until it lets go; that engine is no longer
        reachable through the composer."""
        dropped = 0
        if self._surfaces.pop(spec_ref.spec_hash, None) is not None:
            dropped += 1
        for key, entry in list(self._built.items()):
            if entry.surface.ref == spec_ref:
                del self._built[key]
                dropped += 1
        return dropped

    def _entry(self, engine: object) -> _Built:
        """What `assemble` remembered of `engine`, by identity; `GovernanceBypass` for an engine it did not build
        (a run start that skips the governed path)."""
        built = self._built.get(id(engine))
        if built is None or built.engine() is not engine:
            raise GovernanceBypass("engine: not an agent this composer assembled (G12)")
        return built

    # Manager's decision 1 (02.32) asks for a `weakref.WeakKeyDictionary` keyed by the engine. An `Agent` is not
    # hashable (it defines `__eq__` and no `__hash__`), so `WeakKeyDictionary` refuses it (`TypeError:
    # unhashable type: 'Agent'`). The smallest mechanism that keeps "by identity" and "forgotten with the
    # engine": a dict keyed by `id(engine)` holding a `weakref.ref` to it, read only when the ref still points
    # at the very object (`check`), and an entry removed by the ref's callback when the engine is collected
    # (only if it is still that entry, so an id reused by a later engine is never dropped).
    def _remember(
        self, engine: Agent[Any, Any], kernel: KernelToolCapability, model: GovernedModel, polling: frozenset[str],
        *, surface: _Surface, skill_pins: tuple[dict[str, str], ...] = (), executing: frozenset[str] = frozenset(),
    ) -> None:
        """Remember `engine` with the instances `build_engine` built it with: its last top-level capability is
        the model guard `build_engine` made, the one before it the tool exposure, the one before that the
        request tail and the one before that the pair-integrity validator (its own check has just held that by
        identity), and the recovery check `build_engine` made, wherever it sorted (a `RecoveryInRun` of that very
        class); and the names of its polling tools."""
        key = id(engine)
        built = self._built
        top = engine.root_capability.capabilities
        guard = top[-1]
        exposure = top[-2] if len(top) >= 2 else None
        tail = top[-3] if len(top) >= 3 else None
        pairs = top[-4] if len(top) >= 4 else None
        recovery = next((cap for cap in top if type(cap) is RecoveryInRun), None)
        context_processor = next((cap for cap in top if type(cap) is Compaction), None)
        if not isinstance(guard, ModelGuard):  # build_engine's check held it; never a guard of another kind
            raise SpecRejected({"refusals": ["capabilities: the model guard is not the innermost capability (G1, G12)"]})
        if not isinstance(exposure, ToolExposure):  # held by build_engine's check too
            raise SpecRejected({"refusals": ["capabilities: the tool exposure is not right before the model guard"]})
        if not isinstance(tail, RequestTail):  # held by build_engine's check too
            raise SpecRejected({"refusals": ["capabilities: the request tail is not right before the tool exposure"]})
        if not isinstance(pairs, PairIntegrity):  # held by build_engine's check too
            raise SpecRejected(
                {"refusals": ["capabilities: the pair-integrity validator is not right before the request tail"]}
            )
        if not isinstance(recovery, RecoveryInRun):  # held by build_engine's check too
            raise SpecRejected({"refusals": ["capabilities: the recovery check is missing"]})

        def forget(_: object) -> None:
            if built.get(key) is entry:
                del built[key]

        entry = _Built(
            engine=weakref.ref(engine, forget), kernel=kernel, recovery=recovery, pairs=pairs, tail=tail,
            exposure=exposure, guard=guard, model=model, polling=polling, executing=executing, skill_pins=skill_pins,
            context_processor=context_processor, surface=surface,
        )
        built[key] = entry

    async def resolve_run_spec(self, uow, client_id, spec_hash):
        """04.60 trusted runtime/recovery lookup of a complete validated snapshot."""
        from agentogami.kernel.compose.run_specs import resolve_run_spec
        if client_id != self._client_id:
            raise SpecRejected({"refusals": ["run snapshot belongs to another host client"]})
        return await resolve_run_spec(uow, client_id, spec_hash)

    async def _snapshot(self, spec_ref: SpecRef) -> AgentSpec:
        """The spec of `spec_ref`'s snapshot, validated, its hash, name and version checked."""
        if spec_ref.client_id != self._client_id:
            raise SpecRejected({"refusals": [f"client_id: {spec_ref.client_id} is not this host's client"]})
        query = select(spec_snapshots.c.spec).where(
            spec_snapshots.c.client_id == self._client_id, spec_snapshots.c.spec_hash == spec_ref.spec_hash
        )
        async with self._units(self._scope) as uow:
            stored = (await uow.session.execute(query)).scalar_one_or_none()
        if stored is None:
            raise SpecRejected({"refusals": [f"no spec snapshot of {spec_ref.name} {spec_ref.version} has that hash"]})
        try:
            spec = AgentSpec.model_validate(stored)
        except ValidationError as error:
            raise SpecRejected({"refusals": [f"snapshot: {refusal}" for refusal in refusals_of(error)]}) from None
        if spec_hash(spec) != spec_ref.spec_hash:
            raise SpecRejected({"refusals": ["snapshot: its spec no longer hashes to its spec_hash"]})
        if (spec.name, spec.version) != (spec_ref.name, spec_ref.version):
            raise SpecRejected(
                {"refusals": [f"version: the snapshot is {spec.name} {spec.version}, not {spec_ref.name} {spec_ref.version}"]}
            )
        return spec

    async def evaluation_judge(self, provider_name: str, model_name: str) -> GovernedModel:
        """The 04.98 evaluation judge's `judge`-role `GovernedModel`, built from a deploy file's
        provider and model named by the evaluator's pinned settings, never from any AgentSpec's `models`. The
        same zero-retry build, prices, bound, cost, budget rows and key resolution as a spec role; no fallback
        (a fallback is spec configuration). The output limit is the deploy model's own `max_output`, at most
        `EVALUATION_JUDGE_MAX_OUTPUT_TOKENS` (`judge_output_limit`): a grader needs a verdict, not a file."""
        provider = self._deploy.providers.get(provider_name)
        model = None if provider is None else provider.models.get(model_name)
        if model is None:
            raise SpecRejected({"refusals": ["evaluation judge: the deploy file serves no such provider model"]})
        found = ResolvedRole(provider_name=provider_name, provider=provider, model_name=model_name, model=model,
                             max_output_tokens=judge_output_limit(model.max_output))
        prices = _prices(found)
        # P19 (live gate 8): a grader needs no thinking; its own thinking is turned off where the family allows it.
        judge = replace(await self._provider_model(found, {}, "judge"), thinking_off=True)  # A `judge` level wins
        with _thinking_refused("evaluation judge"):
            return build_model(
                "judge", judge, budget=self._budget, units=self._units,
                bound=request_bound(prices, found.max_output_tokens), cost=usage_cost(prices),
                http_client=self._http_client, routed_transport=self._routed_transport, routed_client=self._routed_client,
            )

    async def knowledge_summarizer(self, provider_name: str, model_name: str, *, max_output_tokens: int) -> GovernedModel:
        """Issue #80, agentic-rag AR.7: the `summarizer`-role `GovernedModel` that writes ONE document's summary, built from a
        row of this deploy file named by the host (`hosts/knowledge_summary.py` chooses the row by the account's plan), never from any
        AgentSpec's `models`. As `evaluation_judge`: the same zero-retry build, prices, bound, cost, budget rows and key resolution as a
        spec role, so every attempt is admitted, recorded and settled on the calling run; and NO fallback, so a request can never be
        answered by another row (a free account's call has nowhere dearer to go). The output limit is the caller's, at most the row's
        own `max_output`; no thinking and no prompt-cache markers, since this is one tools-off request that is never repeated."""
        provider = self._deploy.providers.get(provider_name)
        model = None if provider is None else provider.models.get(model_name)
        if model is None:
            raise SpecRejected({"refusals": ["knowledge summary: the deploy file serves no such provider model"]})
        found = ResolvedRole(provider_name=provider_name, provider=provider, model_name=model_name, model=model,
                             max_output_tokens=min(max_output_tokens, model.max_output))
        prices = _prices(found)
        summarizer = replace(await self._provider_model(found, {}, "summarizer"), thinking_off=True, cache="off")
        with _thinking_refused("knowledge summary"):
            return build_model(
                "summarizer", summarizer, budget=self._budget, units=self._units,
                bound=request_bound(prices, found.max_output_tokens), cost=usage_cost(prices),
                http_client=self._http_client, routed_transport=self._routed_transport, routed_client=self._routed_client,
            )

    def _row(self, name: str, what: str) -> tuple[str, Any, str, Any]:
        """(provider row name, provider, model name, model) of the deploy row that serves `name`; `unserved_refusal` when none does."""
        found = served_model(self._deploy, name)
        if found is None:
            raise unserved_refusal(name, what)
        provider = self._deploy.providers[found[0]]
        return found[0], provider, found[1], provider.models[found[1]]

    def _routed_roles(self, spec: AgentSpec, roles: dict[str, ResolvedRole],
                      route: Mapping[str, tuple[str, tuple[str, ...]]]) -> dict[str, ResolvedRole]:
        """The roles with the operator route's chains in place: each routed role the spec has runs on its model, then its fallbacks in
        the route's order, every one a row of this deploy file (priced, keyed and admitted as the spec's own), each with the role's
        output limit at most its row's. A name no row serves is refused: never run on another model. The embedding role is never
        routed (a knowledge index is pinned to its model)."""
        chosen = dict(roles)
        for role, (model, fallbacks) in route.items():
            if role not in roles or role == "embedding":
                continue
            limit = spec.models[role].max_output_tokens
            links = []
            for name in fallbacks:
                provider_name, provider, model_name, row = self._row(name, "fallback model")
                links.append(ResolvedRole(provider_name=provider_name, provider=provider, model_name=model_name, model=row,
                                          max_output_tokens=min(limit, row.max_output)))
            provider_name, provider, model_name, row = self._row(model, "model")
            chosen[role] = ResolvedRole(provider_name=provider_name, provider=provider, model_name=model_name, model=row,
                                        max_output_tokens=min(limit, row.max_output), fallbacks=tuple(links))
            logger.info("model role %s of %s runs on the operator's route %s:%s with %d fallbacks", role, spec.name,
                        provider_name, model_name, len(links))
        return chosen

    def _chosen_roles(self, spec: AgentSpec, roles: dict[str, ResolvedRole], choice: ModelChoice) -> dict[str, ResolvedRole]:
        """The roles with a managed choice's main model and the chosen embedding row swapped in, each a row of this deploy file
        (priced, keyed and admitted as the spec's own). The main model keeps the spec's fallbacks (without itself) and the spec's
        output limit, at most the row's. A name no row serves is refused, naming Models & Providers: never run on another model."""
        chosen = dict(roles)
        row = self._row

        if choice.model is not None and choice.billing_mode == "managed":
            main = roles[MAIN_ROLE]
            provider_name, provider, model_name, model = row(choice.model, "model")
            if (provider_name, model_name) != (main.provider_name, main.model_name):
                fallbacks = main.fallbacks
                given = chain_for(self._deploy, self._model_chains, choice.model)
                if given is not None:
                    limit = spec.models[MAIN_ROLE].max_output_tokens
                    links = []
                    for name in given:
                        link_provider_name, link_provider, link_model_name, link_row = row(name, "fallback model")
                        links.append(ResolvedRole(provider_name=link_provider_name, provider=link_provider,
                                                  model_name=link_model_name, model=link_row,
                                                  max_output_tokens=min(limit, link_row.max_output)))
                    fallbacks = tuple(links)
                fallbacks = tuple(f for f in fallbacks if (f.provider_name, f.model_name) != (provider_name, model_name))
                chosen[MAIN_ROLE] = ResolvedRole(
                    provider_name=provider_name, provider=provider, model_name=model_name, model=model,
                    max_output_tokens=min(spec.models[MAIN_ROLE].max_output_tokens, model.max_output), fallbacks=fallbacks)
                logger.info("model role main of %s runs on the chosen managed model %s:%s", spec.name, provider_name, model_name)
        if choice.embedding is not None and "embedding" in roles:
            current = roles["embedding"]
            provider_name, provider, model_name, model = row(choice.embedding, "embedding model")
            if (provider_name, model_name) != (current.provider_name, current.model_name):
                chosen["embedding"] = ResolvedRole(provider_name=provider_name, provider=provider, model_name=model_name,
                                                   model=model, max_output_tokens=current.max_output_tokens)
                logger.info("model role embedding of %s runs on %s:%s", spec.name, provider_name, model_name)
        return chosen

    @staticmethod
    def _tuned(provider: ProviderModel, choice: ModelChoice) -> ProviderModel:
        """The spec's own main model with a managed choice's tuning: its thinking level when it sets one (else the deployment's),
        its temperature and its extra parameters (checked against the denylist again when the model is built)."""
        if choice.provider is not None:
            raise ModelSettingsRefused({"refusals": ["model settings: a managed choice brings no provider of its own"]})
        return replace(provider, thinking=choice.thinking if choice.thinking is not None else provider.thinking,
                       temperature=choice.temperature, extra_params=choice.extra_params)

    def _own_model(self, role: str, found: ResolvedRole, spec_limit: int, choice: ModelChoice) -> GovernedModel:
        """`role` on the choice's own provider model (the tenant's key or a local server): no fallback, so the chain holds no
        platform-managed link, and zero prices in the run's currency, so its attempts are admitted and settled (the gateway records
        each one) with no platform spend. The output limit is the smallest of the provider model's, the spec role's and its own."""
        provider = choice.provider
        if provider is None or provider.billing_mode != choice.billing_mode:
            raise ModelSettingsRefused({"refusals": [f"model settings: a {choice.billing_mode} choice names its own provider model"]})
        limit = min(provider.max_output_tokens, spec_limit)
        provider = replace(provider, max_output_tokens=limit)
        unpaid = Prices(currency=found.model.prices.currency, input=0, output=0, cache_read=0, cache_write=0)
        logger.info("model role %s runs on the owner's %s model %s (no fallback)", role, choice.billing_mode, provider.model_name)
        return build_model(
            role, provider, budget=self._budget, units=self._units, bound=request_bound(unpaid, limit), cost=usage_cost(unpaid),
            fallbacks=(), http_client=self._http_client, routed_transport=self._routed_transport, routed_client=self._routed_client,
        )

    async def _provider_model(self, found: ResolvedRole, keys: dict[str, Secret | None], role: str | None = None,
                              absent: dict[str, SecretUnavailable] | None = None) -> ProviderModel:
        """`found`'s provider model, its provider's API key resolved once per provider into `keys` (so an
        unresolvable key is refused here), and the resolver's `resolve` for the provider's reference as the
        model's `key_source`: the gateway resolves it again at every attempt, so a rotated key rebuilds the
        model's SDK client with no restart (02.49 part 2). `role`'s thinking level from the deployment's thinking file, if it sets one
        (`build_model` sends it, or refuses a level the model cannot take; the host refused a spec role's at start, `hosts/thinking_levels.py`)."""
        if found.provider_name not in keys:
            try:
                keys[found.provider_name] = await self._secrets.resolve(found.provider.api_key)
            except SecretUnavailable as unavailable:
                # A link of a chat chain (`absent` given) whose key is missing is built with no key: the gateway skips it at use,
                # recorded, until the key resolves. The caller refuses a role none of whose links has a key.
                if absent is None or unavailable.kind not in KEY_ABSENT:
                    raise
                keys[found.provider_name], absent[found.provider_name] = None, unavailable
        return ProviderModel(
            wire=found.provider.wire,
            base_url=found.provider.base_url,
            model_name=self._model_ids.get(found.provider_name, {}).get(found.model_name, found.model_name),
            api_key=keys[found.provider_name],
            max_output_tokens=found.max_output_tokens,
            unbilled_errors_source=found.provider.unbilled_errors_source,
            cache=found.model.cache,
            cache_ttl=MACHINE_TTL if self._machine_paced else self._deploy.cache_ttl,
            server=found.provider.server,
            reasoning_echo=found.model.reasoning_echo,
            window=found.model.window,
            key_source=functools.partial(self._secrets.resolve, found.provider.api_key),
            max_output=found.model.max_output,
            thinking=None if role is None else self._thinking.get(role),  # type: ignore[arg-type]
            account=found.provider.api_key.secret,  # One key reference is one account, whatever the provider entry's name
        )


@contextlib.contextmanager
def _thinking_refused(what: str, *, owners: bool = False) -> Iterator[None]:
    """A deployment role's thinking level its model cannot take (`gateway.ThinkingRefused`, raised when the model is
    built) is refused as the deploy file's other faults are, with the gateway's sentence; `owners`: the level is the owner's own
    model setting, so the refusal is a `ModelSettingsRefused`, which Studio names."""
    try:
        yield
    except ThinkingRefused as refused:
        if owners:
            raise ModelSettingsRefused({"refusals": [f"{what}: {refused}"]}) from None
        raise SpecRejected({"refusals": [f"{what}: {refused}"]}) from None


def _input_schema(model: type[BaseModel]) -> dict:
    """`model.model_json_schema()`, generated once per class (N3): every approvals listing and every scanner pass checks the
    whole tool registry of a spec against its authority, and generating the JSON schema of every tool each time cost
    about as much as the rest of the listing together. The schema is a function of the class's core schema, which
    Pydantic builds once and replaces on `model_rebuild`; the remembered one is used only while the class still has the
    very core schema it was generated from (held on the class itself, so it dies with the class)."""
    core = model.__pydantic_core_schema__
    held = model.__dict__.get("_agentogami_json_schema")
    if held is None or held[0] is not core:
        held = (core, model.model_json_schema())
        type.__setattr__(model, "_agentogami_json_schema", held)
    return held[1]


def _first_token_s(spec: AgentSpec, thinking: str | None) -> float:
    """How long each model of a role's chain has to start its answer while a later one can be asked. The operator profile (the
    resident brain, whose design turns think long over a large prompt) and a role set to medium or high thinking get the long one:
    a provider may send nothing of that thinking, and its silence is then no failure."""
    long = spec.profile.value == "operator" or thinking in ("medium", "high")
    return LONG_THINKING_FIRST_TOKEN_S if long else FIRST_TOKEN_S


def _tool_authority(tool: ToolSpec) -> str:
    """Stable declaration meaning across builds; fresh function closures are legitimate objects.

    Callback presence is part of the declaration; callback execution remains dispatch's guard.
    Model classes may be freshly built, so their complete JSON schema supplies their declaration.
    """
    # Discover opaque callback values from the live record so later declared callback
    # fields are also handled without broadening or duplicating the contracts schema.
    opaque = {"input_model", *(name for name in ToolSpec.model_fields if callable(getattr(tool, name)))}
    excluded = {name: True for name in opaque}
    if isinstance(tool.approval, ApprovalWhen):
        excluded["approval"] = {"predicate"}
    data = tool.model_dump(mode="json", exclude=excluded)
    if isinstance(tool.approval, ApprovalWhen):
        # Same callback-presence identity as resource/domain/precondition hooks.
        # The executable is retained in the checked surface, never serialized.
        data["approval"]["predicate"] = True
    data["input_schema"] = _input_schema(tool.input_model)
    data["callbacks"] = {name: getattr(tool, name) is not None for name in opaque - {"input_model"}}
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _prices(found: ResolvedRole) -> Prices:
    """The deploy file's prices of `found`'s model (each model of a chain has its own, 02.52)."""
    return Prices(**found.model.prices.model_dump())


def _library_card(port, spec, capabilities, catalog):
    """`async (identity) -> card text | None` for a built agent (`today_applies`: assist or act, or an operator with the code
    sandbox; never the brain) whose spec searches knowledge through the shipped retrieval descriptor and the host's own retrieval
    port, bound to this spec's audience as the descriptor's port is (`parts._audience_bound`) and given its index and source list.
    None otherwise: no retrieval, another descriptor, no port, or a port without the hook (the test world's pinned copy)."""
    checked = capabilities.get("retrieval")
    if (checked is None or port is None or not today_applies(spec)
            or catalog.get("retrieval") != "agentogami.capabilities.retrieval.descriptor:descriptor"
            or getattr(checked.config, "search", None) is False):   # It carries all it reads, so there is nothing to search
        return None
    import inspect
    if inspect.getattr_static(type(port), "for_audience", None) is not None:
        port = port.for_audience(spec.audience)
    if inspect.getattr_static(type(port), "library", None) is None:
        return None
    config = checked.config
    return functools.partial(port.library, index=config.index, sources=config.sources)


def _pinned_block(port, spec, capabilities, catalog):
    """`async (identity) -> pinned block | None` for a built agent (`today_applies`, as the library card) whose shipped retrieval
    config pins sources, through the host's own retrieval port bound to the spec's audience, index, list and pins. None otherwise: no
    pins, another descriptor, no port, or a port without the hook (then nothing is placed and the agent searches as before)."""
    checked = capabilities.get("retrieval")
    if (checked is None or port is None or not today_applies(spec) or not getattr(checked.config, "pinned", None)
            or catalog.get("retrieval") != "agentogami.capabilities.retrieval.descriptor:descriptor"):
        return None
    import inspect
    if inspect.getattr_static(type(port), "for_audience", None) is not None:
        port = port.for_audience(spec.audience)
    if inspect.getattr_static(type(port), "pinned", None) is None:
        return None
    config = checked.config
    return functools.partial(port.pinned, index=config.index, sources=config.sources,
                             pins=tuple((pin.source, pin.sha256) for pin in config.pinned))


def _agent_bound(port, spec):
    """S1 / (review round 1, finding 3): the host's code sandbox port bound to the spec being built, so its sidecar
    and skills are that agent's own. A port without the hook is passed unchanged (as parts._audience_bound)."""
    if port is None:
        return None
    import inspect
    bind = inspect.getattr_static(type(port), "for_agent", None)
    return port if bind is None else port.for_agent(spec)
