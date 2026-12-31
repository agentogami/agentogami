"""`validate(spec, deploy)`: the validator of design section 10.3 (compose-context.md section 2 rows L14, L17,
L23, section 4.3, section 5 rows 02.91 and 02.92; dispatch-policy.md L124; gateway-budget.md section 2 L19-20;
(2), (2), work items 02.91, 02.92, 02.57 and 02.57b).

It is pure: no database, no network, no model, and it holds no secret. So `agentogami check --json` (02.46)
and the brain's `check_spec` (02.03) call it without a database, and `Composer.register` calls it before it
writes anything. (The one thing it runs is the import of the client's tool modules, to read each tool's
`ToolSpec`: that is `tools.modules`, and an import error is named by its type only.)

The report lists every refusal at once, in the table's order, because a person fixes the spec once, not once
per error (Hermes's `validate_config_structure` collects its issues the same way). Each refusal names its
`rule`, its `where` (the spec path), what is wrong and, in `hint`, how to fix it. A message or hint never
quotes a secret or a value of the deploy file's settings (a URL, a secret reference, a price source).

The rules, in order. Each refuses its spec in every profile and environment unless it says otherwise.

- `profile`: first, because the profile decides what the later rules admit (`profiles.py`, 02.92). A profile with
  no file (`research`, `operator`: spec 04) is refused everywhere; an unverified profile is refused outside `dev`
  (design section 10.3 L1031);
- `mcp-resource`, `mcp-lookup`, `mcp-ref-arg`: 04.10's static allowlist checks, including hidden lookups;
- `mcp-approval`: the entry's effective approval is not admitted by the profile (READ alone defaults to never);
- `mcp`, `skills`: an entry of that section (their runtime assembly is not built yet). MCP bindings load and
  their static rules are checked offline; the `mcp` runtime refusal stays until 04.11-13;
- `capabilities`: 04.02 loads enabled descriptors only from the host-provided catalog (04.01) and
  validates config, requires against enabled provides, and kernel_compat against the core release.
  Provider strings, secrets and environment details are refused before and after config validation.
  Findings omit config keys, values and arbitrary validator text. The report lists static metadata.
  Valid descriptors pass this static check; 04.03 separately builds and governs their parts at
  assembly. Validation never calls build. The kernel never imports `agentogami.capabilities` directly;
- `instructions-file`: instructions that still name a file (the spec was not loaded with `load_agent_spec`);
- `main-role`: no `main` role, the agent's model;
- `model-unresolved`: a role's model or fallback that is not `provider:model` on the deploy file;
- `max-output`: `max_output_tokens` over the model's `max_output`;
- `currency`: prices (every role's model and fallback), the budget and the deploy file's `budget.principal_day`
  in more than one currency (02.42, C10: the principal's day allowance failed only at boot before);
- `window-floor`: a model or fallback with a context window under `MINIMUM_CONTEXT_LENGTH`;
- `output-fills-window`: a model or fallback whose `max_output` plus the gateway's `FRAMING_TOKENS` is not below its
  `window`: no request could fit its input and its output limit, so every one would stop with `context` (02.53's
  fit, `gateway/model.py`; the 02.53 review's F4);
- `unpriced`: in `prod`, a model or fallback whose input and output prices are both 0, except on the operator's own server
  (`server: ollama` or `vllm`), which charges nothing per token;
- `cache-unchecked`: a model or fallback with `cache: on` and no `cache_checked`, the date of the admin's
  one-conversation check that its cache markers are read. `auto` and `off` need none;
- `echo-unsupported`: a model or fallback with `reasoning_echo: true` whose type ignores it:
  on the anthropic wire, on a local server (`ollama`, `vllm`), and a Claude or Gemini model, which
  `gateway.provider_type` types before the opt-in. The opt-in only turns the echo on, so where it could
  change nothing (a copied entry, a wrong model) it is refused, not silently ignored;
- `spend`: what `check_spend` returns for the budget and the environment (02.61), one refusal per problem;
- `zero-deadline`: a run deadline of 0 (`limits.per_run.deadline`, or the profile's default): a run would have
  no time at all, and the host's root scope refuses it at boot (02.42, C10; `policy.root.RootScopeBinding`);
- `execute`: an `EXECUTE` tool (no isolated backend exists until specs 03 and 04);
- `exec-capability`: the `exec` capability on an agent that is not explicitly internal, read
  statically so a check never says ok to a spec whose build assembly then refuses (05.18);
- `memory-capability`: the `memory` capability under a profile that admits no `WRITE_IDEMPOTENT` tool or no approval
  (its write tools ask for approval), for the same reason;
- `write-under-assist`: a `WRITE_*` tool the spec's profile does not admit (`assist.yaml` adds only `read`);
- `unclassified-under-assist`: an `UNKNOWN` tool the profile does not admit (asked every call, and
  `assist` admits no approval); under `act` it passes;
- `approval-under-assist`: under a profile that admits no approval (`assist`), a `policy.approvals` entry or a
  tool whose approval is not `never` (an entry for a tool the agent does not have is not counted when every tool the
  agent can have is a read: no connector and only the read-only capabilities). These three ask the resolved profile, not its name; for a profile with no
  file they say nothing, since `profile` has refused it;
- `write-without-reviewer`: a tool that is not a read and asks for approval (an `UNKNOWN` effect, or an `ApprovalAlways`
  rule; not a write whose rule is `never`, and not `ApprovalWhen`, whose reviewer default the host may supply)
  without a `policy.approvals` entry whose reviewer role is in `policy.roles`, and, for a customer-facing agent,
  without `not_requester` (not under a profile that admits no approval, where the rules above refuse it).
  A connector write (WR1) needs the policy's one `connector.write` rule instead, with a declared role. the tools an
  enabled capability declares it builds (`declared_tools`: the shop's `update_order_status`, `create_schedule`) are checked
  too, so a spec the served host's assembly would refuse is refused here, before any host binds the capability;
- `reconcilable-lookup`: a `WRITE_RECONCILABLE` tool without `lookup_outcome`;
- `write-resource-key`: a `WRITE_*` tool without `resolve_resource`;
- `tools-import`: a tool module that does not import, declares no tool, or declares a name another module does, and
  a legacy tool 02.72's adapter refuses. A legacy tool the adapter takes is judged by the rules above like a native
  one, by its ToolSpec (02.02 part a: `unknown` unless `read_only=True`). Also two `@volatile` functions in
  the listed modules (02.02 part b: a composition takes one);
- `typed-answer`: an answer schema (`output.schema`) that is not a valid JSON Schema, or `output` together with
  `answer_signals` or with a module's reply tool (`ToolSpec.reply`; no capability contributes one today, and runtime
  validates the stored answer once more after its markers are placed and it is redacted);
- `token-account`: an `identity.tokens` entry whose account is `*`, the reserved tenant of the client-wide rows
  (`policy.tenancy.CLIENT_WIDE_TENANT`; `principal_for` would refuse it only at the host's boot);
- `token-duplicate`: an `identity.tokens` entry for the account and user of an earlier entry: two tokens would map
  to one principal, and the deploy file says which tokens a person holds once. Named by index, never by a
  value.

Refused by the schema, so `validate` never sees them (`load_agent_spec` raises `SpecRejected`):

- `ceiling`: `budget.mode: ceiling` (`BudgetMode` has only `brake`; `check_spend` still refuses it);
- `secrets`: a key, token or connection string anywhere in `agent.yaml`, `instructions` included;
- `limits-infinite`: an infinite or non-positive limit, such as `limits.per_run.model_requests: .inf`;
- `policy-removes-approval`: a `policy.approvals.<x>` entry carrying an `approval:` key (unknown key);
- `provider-run-tools`: a top-level `builtin_tools:` key (unknown key);
- `output`: an answer schema whose root is not an object, that names another document (`$schema`, `$id`, a `$ref` that
  leaves it), or that is deeper or longer than its limits (`contracts.OutputSpec`).

Warnings are reported and not refused, and `ok` ignores them (the same record as a refusal, in
`ValidationReport.warnings`):

- `profile-unverified`: in `dev`, a spec whose resolved profile is unverified;
- `ollama-window`: a model or fallback on an Ollama server (`server: ollama`). The deploy file's `window` is not sent
  to Ollama (its OpenAI-compatible endpoint takes no context setting from a request), so it is what Ollama must be
  set up to give the model, and this check, which makes no network call, cannot see whether it is. The connection
  test reads it from the server (`gateway/ollama_context.py`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentogami.validation_reports import CapabilityReport, Refusal, ValidationReport, _ReportRecord
from agentogami.contracts import AgentSpec, ApprovalAlways, ApprovalNever, Cost, EffectClass, Profile
from agentogami.kernel.budget import check_spend
from agentogami.kernel.compose.capabilities import CheckedCapability, check_capabilities
from agentogami.kernel.compose.deploy import DeployModelSpec, DeploySpec, ProviderSpec, TokenSpec
from agentogami.kernel.compose.load import names_a_file
from agentogami.kernel.compose.mcp import allowlist_problems, approval_for, name_problems
from agentogami.kernel.compose.profiles import ProfileNotBuilt, ResolvedProfile, load_profile
from agentogami.kernel.compose.tools import Binding, gather_bindings, gather_volatile
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.dispatch.fixtures import LostResponseDeclaration
from agentogami.kernel.events.answer_schema import schema_problems
from agentogami.connector_recipes import CONNECTOR_WRITE_RULE, EMAIL_TOOL, connector_writes as _connector_writes
from agentogami.kernel.gateway.pricing import FRAMING_TOKENS, Prices, request_bound
from agentogami.kernel.gateway.provider_types import provider_type
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT

__all__ = [
    "MAIN_ROLE",
    "MINIMUM_CONTEXT_LENGTH",
    "Refusal",
    "ResolvedRole",
    "ValidationReport",
    "checked",
    "validate",
]

MAIN_ROLE = "main"

# Ported from hermes-agent@0a374d167 agent/model_metadata.py:MINIMUM_CONTEXT_LENGTH (L272: "Sessions,
# model switches and cron jobs reject models below this (too little working memory)"). Here every
# stage-2 role is the agent's or the summarizer's model, so every role's model and fallback.
MINIMUM_CONTEXT_LENGTH = 64_000

_DEV = "dev"
_PROD = "prod"
_WRITES = frozenset({EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE, EffectClass.WRITE_UNSAFE})


@dataclass(frozen=True)
class ResolvedRole:
    """A role resolved on the deploy file: its provider and model, by name and by spec, and its
    fallbacks, resolved the same way, in the spec's order (02.52; each with the role's max output)."""

    provider_name: str
    provider: ProviderSpec
    model_name: str
    model: DeployModelSpec
    max_output_tokens: int
    fallbacks: tuple[ResolvedRole, ...] = ()


@dataclass(frozen=True)
class _Use:
    """One model a role names: the role's own model, or one of its fallbacks, with where it is."""

    role: str
    where: str
    model_id: str
    found: ResolvedRole | None
    why: str | None


@dataclass(frozen=True)
class _ActRequirements:
    """03.25: explicit trusted host factories; this makes no liveness claim.

    Host/check wiring supplies actual factories. Compose never imports hosts
    and never infers a deployed capability from a Boolean or an installed name.
    """
    postgres: object = None
    approval_endpoint: object = None
    scanner: object = None
    reconciler: object = None
    operator_queue: object = None


@dataclass(frozen=True)
class _Facts:
    """What the rules read: the spec, the environment, every model use, the tools, the deploy file's
    principal day allowance and its token table, and the ids of the capability catalog."""

    spec: AgentSpec
    env: str
    profile: ResolvedProfile | None  # None: the spec's profile has no file (`research`, `operator`)
    uses: tuple[_Use, ...]
    bindings: tuple[Binding, ...]  # native and legacy alike: the rules read each one's `spec` (02.02 part a)
    import_problems: tuple[str, ...]
    principal_day: Cost | None = None
    tokens: tuple[TokenSpec, ...] = ()
    capabilities: Mapping[str, CheckedCapability] = field(default_factory=dict)
    capability_failures: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    execution: _ExecutionBinding | None = None
    mcp_bindings: frozenset[str] = frozenset()
    act_requirements: _ActRequirements | None = None
    deployment_max_depth: int = 0
    channels: tuple[str, ...] = ()
    contributed_by: str | None = None  # the capability whose built tools are checked (`_contributed_tools`); None: a module's or the spec's
    client_mcp: Mapping[str, Mapping] = field(default_factory=dict)   # item C: {server: declaration} of the client's own MCP modules


_Found = tuple[str, str, str]
"""A rule's finding: where, message and hint."""
_Table = tuple[tuple[str, Callable[[_Facts], Iterable[_Found]]], ...]
"""A table of rules (or of warnings): the id each finding is reported under, and the check."""


def validate(spec: AgentSpec, deploy: DeploySpec, *, catalog: Mapping[str, str] | None = None,
             execution: _ExecutionBinding | None = None,
             act_requirements: _ActRequirements | None = None, _client_root=None) -> ValidationReport:
    """Every refusal of `spec` on `deploy`, in the rule table's order (see the module docstring). `catalog` is the
    capability catalog's map (`agentogami.capabilities.catalog.CATALOG`, which the host gives the `Composer`); none
    is an empty one, so every `capabilities:` entry is unknown. See spec 04 R2/R3/R9/R10 and Contracts,
    design sections 4.1/5/10.3, (04.02). Enabled configs are validated without build or resources."""
    return checked(spec, deploy, catalog=catalog, execution=execution,
                   act_requirements=act_requirements, _client_root=_client_root)[1]


def checked(
    spec: AgentSpec, deploy: DeploySpec, *, catalog: Mapping[str, str] | None = None,
    execution: _ExecutionBinding | None = None,
    act_requirements: _ActRequirements | None = None,
    _client_root=None,
) -> tuple[dict[str, ResolvedRole], ValidationReport]:
    """The spec's roles resolved on `deploy` (each role's own model, as far as it resolves, with its
    fallbacks that resolve) and the report `validate` gives. Compose builds from the roles when the
    report is ok, which every role's model and fallback must resolve for."""
    roles, report, _ = _checked(spec, deploy, catalog=catalog, execution=execution,
                                act_requirements=act_requirements, _client_root=_client_root)
    return roles, report


def _checked(
    spec: AgentSpec, deploy: DeploySpec, *, catalog: Mapping[str, str] | None = None,
    execution: _ExecutionBinding | None = None,
    act_requirements: _ActRequirements | None = None,
    _client_root=None,
) -> tuple[dict[str, ResolvedRole], ValidationReport, dict[str, CheckedCapability]]:
    """The same static check, retaining its exact checked descriptor/config instances for assembly."""
    # Pattern from hermes-agent@0a374d167 hermes_cli/config.py:validate_config_structure (L1228-1267:
    # every check appends its issue to one list, returned whole; `_issue` L1041 takes a message and a
    # hint), with changes: the checks are the rule table below, each refusal is final (no warnings), and
    # the rule ids give the report its order.
    # Pattern from codex@a956835 codex-rs/config/src/config_requirements.rs:ConfigRequirements (L163: what
    # the configuration must satisfy, checked in one place), with changes: the requirements are design
    # section 10.3's, read from the deploy file and the spec's tools.
    uses = tuple(_uses(spec, deploy))
    bindings, problems = gather_bindings(spec.tools.modules, _client_root=_client_root)
    # The client's `@volatile` functions: two are refused at `register`, so `agentogami check` must say so (02.02 part b).
    # A module that does not import is told once, by the first walk.
    problems += [problem for problem in gather_volatile(spec.tools.modules, _client_root=_client_root)[1]
                 if problem not in problems]
    try:
        profile: ResolvedProfile | None = load_profile(spec.profile)
    except ProfileNotBuilt:
        profile = None  # the `profile` rule refuses it; a broken profile file is a defect and raises
    capabilities, capability_failures = check_capabilities(catalog or {}, spec.capabilities)
    from agentogami.kernel.compose.kept_queries import client_mcp_servers
    client_servers = client_mcp_servers(_client_root, spec.tools.modules) if _client_root is not None else {}
    # a connected server never takes the name of one the operator's deploy file binds (whose key would it send?)
    shadowed = sorted(set(client_servers) & set(deploy.mcp))
    client_servers = {name: found for name, found in client_servers.items() if name not in shadowed}
    problems = (*problems, *(f"a connected MCP server is named {name!r}, which the operator's deploy file also binds"
                             for name in shadowed))
    facts = _Facts(
        spec, deploy.environment, profile, uses, tuple(bindings), tuple(problems), deploy.budget.principal_day,
        deploy.identity.tokens, capabilities, capability_failures,
        execution=execution, mcp_bindings=frozenset(deploy.mcp) | frozenset(client_servers),
        act_requirements=act_requirements, client_mcp=client_servers,
        deployment_max_depth=getattr(deploy.capabilities.get("delegation"), "max_depth", 0),
        channels=deploy.channels,
    )
    roles = {
        use.role: replace(use.found, fallbacks=tuple(
            other.found for other in uses
            if other.role == use.role and other.where != use.where and other.found is not None
        ))
        for use in uses if use.where == f"models.{use.role}" and use.found is not None
    }
    report = ValidationReport(
        environment=deploy.environment,
        profile=spec.profile,
        refusals=_findings(_RULES, facts),
        warnings=_findings(_WARNINGS, facts),
        capabilities=tuple(CapabilityReport(
            id=key, version=item.version, provides=tuple(sorted(item.provides)),
            requires=tuple(sorted(item.requires)), config_schema=item.config_schema,
        ) for key, item in sorted(capabilities.items())),
    )
    return roles, report, capabilities


def _contributed_tools(spec: AgentSpec, env: str, bindings: Sequence[Binding],
                       *, execution: _ExecutionBinding | None = None, owner: str | None = None) -> tuple[Refusal, ...]:
    """Apply the existing tool rules to declared built parts; build remains absent from validate. A capability's
    own write that asks (the shop's `update_order_status`) needs its reviewer rule like a module tool's."""
    facts = _Facts(spec, env, load_profile(spec.profile), (), tuple(bindings), (), execution=execution, contributed_by=owner)
    return _findings(tuple((name, rule) for name, rule in _RULES if rule in (
        _execute, _write_under_assist, _unclassified_under_assist, _approval_under_assist,
        _reconcilable_lookup, _idempotency_window, _write_resource_key, _mcp_names, _write_without_reviewer,
    )), facts)


def _findings(table: _Table, facts: _Facts) -> tuple[Refusal, ...]:
    return tuple(
        Refusal(rule=rule, where=where, message=message, hint=hint)
        for rule, check in table
        for where, message, hint in check(facts)
    )


def _uses(spec: AgentSpec, deploy: DeploySpec) -> Iterable[_Use]:
    # Round 17c: the resident brain (profile `operator`, which a draft cannot select) REQUESTS its output limit; the model row it
    # runs on caps it (the effective reserve is min(request, the row's max_output)), so the brain composes on any row, a sonnet one with
    # 8,192 too. A built agent's role is the designer's declared limit and is still refused over its row (`max-output`).
    resident = spec.profile is Profile.OPERATOR
    for role, role_spec in spec.models.items():
        # W11a: the summarizer's limit is the same kind of request on every profile: the largest summary
        # asked for (10,000 tokens), capped to the row the summary is written on (the summary's target follows the capped limit, summary_validation).
        requested = resident or role == "summarizer"
        yield _use(role, f"models.{role}", role_spec.model, deploy, role_spec.max_output_tokens, requested)
        # A fallback is a backup that answers only when the role's model failed, so its limit is a request on every profile,
        # capped to ITS row (a built agent's chain is the deployment's: Terra at 8,192, then a Sonnet row of 4,096). The role's own
        # model above stays strict for a built agent.
        for index, fallback in enumerate(role_spec.fallback):
            yield _use(role, f"models.{role}.fallback.{index}", fallback, deploy, role_spec.max_output_tokens, True)


def _use(role: str, where: str, model_id: str, deploy: DeploySpec, max_output_tokens: int, requested: bool = False) -> _Use:
    found, why = _resolve(model_id, deploy, max_output_tokens, requested)
    return _Use(role, where, model_id, found, why)


def _resolve(model_id: str, deploy: DeploySpec, max_output_tokens: int,
             requested: bool = False) -> tuple[ResolvedRole | None, str | None]:
    """`provider:model` on the deploy file, or why not."""
    provider_name, colon, model_name = model_id.partition(":")
    if not colon or not provider_name or not model_name:
        return None, f"{model_id} does not name provider:model"
    provider = deploy.providers.get(provider_name)
    if provider is None:
        return None, f"{model_id}: the deploy file has no provider {provider_name}"
    model = provider.models.get(model_name)
    if model is None:
        return None, f"{model_id}: provider {provider_name} lists no model {model_name}"
    if requested:
        max_output_tokens = min(max_output_tokens, model.max_output)
    return ResolvedRole(provider_name, provider, model_name, model, max_output_tokens), None


# --------------------------------------------------------------------------------------------
# The rules, in the table's order
# --------------------------------------------------------------------------------------------


def _profile(facts: _Facts) -> Iterable[_Found]:
    # The profile file says whether the profile exists and whether its requirements are met (`profiles.py`);
    # this rule refuses a spec that names one that does not exist, or one that is unverified outside dev.
    name = facts.spec.profile.value
    if facts.profile is None:
        yield (
            "profile",
            f"the {name} profile is not built in stage 2: research and operator are spec 04's",
            "use the assist profile, or the act profile with its spec 03 requirements, until spec 04 builds it",
        )
    elif not facts.profile.verified and facts.env != _DEV:
        yield (
            "profile",
            f"the {name} profile is unverified until spec 03 meets its requirements "
            f"({', '.join(facts.profile.requires)}), so {facts.env} refuses it (design section 10.3)",
            f"use the assist profile in {facts.env}, or run this spec in dev only, until spec 03 verifies the {name} profile",
        )


def _profile_unverified(facts: _Facts) -> Iterable[_Found]:
    if facts.profile is not None and not facts.profile.verified and facts.env == _DEV:
        name = facts.spec.profile.value
        yield (
            "profile",
            f"the {name} profile is unverified: spec 03 has not met its requirements "
            f"({', '.join(facts.profile.requires)}), so only dev runs it",
            f"keep this spec in dev: test and prod refuse the {name} profile until spec 03 verifies it",
        )


def _ollama_window(facts: _Facts) -> Iterable[_Found]:
    for use in facts.uses:
        found = use.found
        if use.role == "embedding" or found is None or found.provider.server != "ollama":
            continue
        window = found.model.window
        yield (
            use.where,
            f"{use.model_id} runs on an Ollama server, which is not told its window of {window:,} tokens: Ollama's "
            "OpenAI-compatible endpoint takes no context setting from a request, so Ollama runs the model with its own "
            "context (4,096 tokens by default on a machine with under 24 GiB of VRAM) and drops the oldest messages of a "
            "longer prompt without an error",
            f"set Ollama to give this model at least {window:,} tokens: start it with OLLAMA_CONTEXT_LENGTH={window}, or "
            f"make the model from a Modelfile with PARAMETER num_ctx {window}; `ollama ps` shows the context a loaded "
            "model runs with",
        )


def _fixture_findings(tools, fixtures, callbacks):
    """Validate declarations; only the offline F3 checker certifies execution.

    ToolBinding keeps fixtures opaque. Importing the testing driver here would
    reach hosts above compose, so inspect only its declared spec/callback: a
    `LostResponseDeclaration` (its harness is the test kit's, module review F4),
    or a fixture that carries its own `setup` or `bind`.
    """
    for tool in tools:
        if tool.effect not in _WRITES:
            continue
        matches = [fixture for fixture in fixtures if getattr(fixture, "spec", None) == tool
                   and getattr(fixture, "callback", None) == callbacks.get(tool.name)
                   and (isinstance(fixture, LostResponseDeclaration) or callable(getattr(fixture, "setup", None))
                        or callable(getattr(fixture, "bind", None)))]
        if len(matches) != 1 or callbacks.get(tool.name) is None:
            yield (f"tools.{tool.name}.fixtures", "write tool requires one fixture bound to its exact declaration and callback",
                   "declare and exercise the tool's real lost-response fixture with agentogami test")


def _act_requirements(facts: _Facts) -> Iterable[_Found]:
    if facts.profile is None or not facts.profile.requires:
        return
    binding = facts.act_requirements
    trusted = binding if isinstance(binding, _ActRequirements) else _ActRequirements()
    available = {
        "postgres": callable(trusted.postgres),
        "approval-endpoint": callable(trusted.approval_endpoint),
        "scanner": callable(trusted.scanner) and callable(trusted.reconciler),
        "operator-queue": callable(trusted.operator_queue),
        "execution-backend": (isinstance(facts.execution,_ExecutionBinding)
            and facts.execution.mode == 'isolated'
            and any(facts.execution.permits(name,facts.env) for name in facts.execution.requests)),
    }
    
    # with changes: aggregate absent capabilities in every environment, with no
    # debug bypass, credentials or configuration values in diagnostics.
    for requirement in facts.profile.requires:
        if requirement == "write-fixtures":
            yield from _fixture_findings((item.spec for item in facts.bindings),
                tuple(fixture for item in facts.bindings for fixture in getattr(item, "fixtures", ())),
                {item.spec.name: getattr(item, "fn", None) for item in facts.bindings})
        elif not available.get(requirement, False):
            yield (f"profile.requires.{requirement}", f"profile requires a trusted host binding for {requirement}",
                   "use the kernel host with its PostgreSQL, approval, recovery scanner and operator services")


def _as_classified(entry, want: Mapping) -> bool:
    """Whether an allowlist entry of a connected server is exactly the platform's classification of that tool."""
    return (entry.effect.value == want.get("effect") and list(entry.scopes) == list(want.get("scopes") or ())
            and entry.schema_hash == want.get("schema") and entry.approval == want.get("approval")
            and entry.resource == want.get("resource")
            and entry.lookup is None and entry.ref_arg is None and entry.idempotency_window_s is None)


def _mcp(facts: _Facts) -> Iterable[_Found]:
    from agentogami import client_mcp
    if len(facts.client_mcp) > client_mcp.MAX_SERVERS:
        yield ("mcp", f"an agent can use at most {client_mcp.MAX_SERVERS} MCP servers the client connected",
               "take a server out with remove_capability or set_tool first")
    for server, config in facts.spec.mcp.items():
        if server in facts.client_mcp:
            # The client's own server. Never one the operator's deploy file also names, only the reads its
            # declaration holds (the server's own word, or a name the client approves with the build) and writes that ask, and
            # no more tools than the cap.
            if len(config.allow) > client_mcp.MAX_TOOLS:
                yield (f"mcp.{server}", f"at most {client_mcp.MAX_TOOLS} tools of a connected MCP server can be used",
                       "keep the tools the agent needs")
            # S2-1: the allowlist is exactly what the platform classified at discovery (the module's `tools`), so a draft a
            # workspace user edited cannot mark a write as a read, drop its approval or widen its scopes.
            declared = facts.client_mcp[server].get("tools")
            if not declared:
                yield (f"mcp.{server}", "this connected server's tools have not been listed by the platform yet",
                       "list its tools (propose_connector source mcp_discover), then switch it on again")
            for tool_name, entry in sorted(config.allow.items()):
                want = (declared or {}).get(tool_name)
                if declared and (want is None or not _as_classified(entry, want)):
                    yield (f"mcp.{server}.allow.{tool_name}",
                           "this entry is not the classification the platform made of the tool when it listed the server",
                           "switch the server on again with add_mcp_server; an entry's effect, scopes, pin, approval and "
                           "resource are never written by hand")
                if entry.effect not in (EffectClass.READ, EffectClass.WRITE_UNSAFE):
                    yield (f"mcp.{server}.allow.{tool_name}.effect",
                           "a tool of a server the client connected is a read or a write that asks on every call",
                           "connect the server again so the platform classifies its tools")
        if server not in facts.mcp_bindings:
            yield (f"mcp.{server}", "MCP server requires its reviewed deployment binding",
                   "declare this server's authenticated HTTP or vetted stdio binding in the deploy file")
            continue
        if any(entry.ref_arg is not None and entry.effect not in (
                EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE, EffectClass.WRITE_UNSAFE)
               for entry in config.allow.values()):
            yield (f"mcp.{server}", "MCP hidden reference injection requires a declared write",
                   "use ref_arg only on a reviewed write; the lookup accepts that same argument name")


def _mcp_names(facts: _Facts) -> Iterable[_Found]:
    yield from name_problems(facts.spec.mcp, (binding.spec.name for binding in facts.bindings))


def _mcp_rule(name: str) -> Callable[[_Facts], Iterable[_Found]]:
    def check(facts: _Facts) -> Iterable[_Found]:
        for rule, where, message, hint in allowlist_problems(facts.spec.mcp):
            if rule == name:
                yield where, message, hint
    return check


def _mcp_approval(facts: _Facts) -> Iterable[_Found]:
    if facts.profile is None or facts.profile.approvals:
        return
    for server_name, server in sorted(facts.spec.mcp.items()):
        for tool_name, entry in sorted(server.allow.items()):
            if approval_for(entry) != "never":
                yield (
                    f"mcp.{server_name}.allow.{tool_name}.approval",
                    "this MCP entry requires approval, which the profile does not admit",
                    "use a profile that admits approval; approval: never is for READ entries only",
                )


def _capabilities(facts: _Facts) -> Iterable[_Found]:
    # Static descriptor/config checks only. Built parts are checked separately at assembly (04.03).
    for capability in facts.spec.capabilities:
        where = f"capabilities.{capability}"
        item = facts.capabilities.get(capability)
        problems = facts.capability_failures.get(capability, ()) if item is None else item.problems
        for problem in problems:
            yield where, problem, "correct the enabled capability's descriptor, requirements or config"


def _skills(facts: _Facts) -> Iterable[_Found]:
    for index, _ in enumerate(facts.spec.skills):
        yield (
            f"skills.{index}",
            "skill sources and pins require verification at the trusted client or released library root",
            "use Composer with the explicit client root, or check from the client package",
        )


def _instructions_file(facts: _Facts) -> Iterable[_Found]:
    if names_a_file(facts.spec.instructions):
        yield (
            "instructions",
            "the instructions name a file, so the model would be sent the file's name",
            "load agent.yaml with load_agent_spec, which reads the file into the spec, or write the text itself",
        )


def _main_role(facts: _Facts) -> Iterable[_Found]:
    if MAIN_ROLE not in facts.spec.models:
        yield (
            "models",
            f"no {MAIN_ROLE} role, the agent's model",
            f"add a {MAIN_ROLE} role under models: with a provider:model and a max_output_tokens",
        )


def _model_unresolved(facts: _Facts) -> Iterable[_Found]:
    for use in facts.uses:
        if use.why is not None:
            yield (
                use.where,
                use.why,
                "name the model as provider:model, on a provider and a model the deploy file lists "
                "(its providers are the allowlist)",
            )


def _max_output(facts: _Facts) -> Iterable[_Found]:
    for use in facts.uses:
        if use.role == "embedding":
            continue  # 04.83: embeddings have input tokens and vector dimensions, no output-token limit.
        found = use.found
        if found is not None and found.max_output_tokens > found.model.max_output:
            yield (
                f"models.{use.role}.max_output_tokens",
                f"{use.model_id}: max_output_tokens {found.max_output_tokens} is over the model's max_output "
                f"{found.model.max_output}",
                f"lower max_output_tokens to at most {found.model.max_output}, or pick a model with a larger output limit",
            )


def _tasks_principal_budget(facts: _Facts) -> Iterable[_Found]:
    """C10 / brain-growth4.1: Tasks cannot bypass the principal-period brake."""
    if "tasks" in facts.spec.capabilities and facts.principal_day is None:
        yield ("budget.principal_day", "Tasks requires a principal-period budget",
               "configure budget.principal_day before enabling Tasks")


def _currency(facts: _Facts) -> Iterable[_Found]:
    # Every resolved model counts, a role's fallback too: it may answer in place of the model (02.90 review F8).
    # The deploy file's principal day allowance counts too (02.42, C10): `period_allowances` refuses two
    # currencies, which before this rule was found only when a host started.
    currencies = {use.found.model.prices.currency for use in facts.uses if use.found is not None}
    if facts.spec.budget.currency is not None:
        currencies.add(facts.spec.budget.currency)
    if facts.principal_day is not None:
        currencies.add(facts.principal_day.currency)
    if len(currencies) > 1:
        yield (
            "budget",
            f"prices and budget are in one currency, not {', '.join(sorted(currencies))}",
            "price the models of every role and fallback, and write the budget and the deploy file's "
            "budget.principal_day, in one currency",
        )


def _window_floor(facts: _Facts) -> Iterable[_Found]:
    for use in facts.uses:
        if use.role == "embedding":
            continue  # The tool-calling floor does not apply to the embedding endpoint.
        if use.found is not None and use.found.model.window < MINIMUM_CONTEXT_LENGTH:
            # Adapted from hermes-agent@0a374d167 agent/agent_init.py:_enforce_minimum_context (L2069; the
            # message L2103-2107 and the hosted-endpoint remedy L2096-2102): the window is the deploy
            # file's here, not probed, and the floor is stated in tokens.
            yield (
                use.where,
                f"{use.model_id} has a context window of {use.found.model.window:,} tokens, which is below the "
                f"minimum {MINIMUM_CONTEXT_LENGTH:,} required for reliable tool-calling",
                f"Choose a model with at least {MINIMUM_CONTEXT_LENGTH:,} tokens of context. If the deploy file "
                "lists a window smaller than the model's true window, set the model's window in the deploy file "
                f"to the real value (this must be at least {MINIMUM_CONTEXT_LENGTH:,}).",
            )


def _output_fills_window(facts: _Facts) -> Iterable[_Found]:
    for use in facts.uses:
        if use.found is None or use.role == "embedding":
            continue
        model = use.found.model
        if model.max_output + FRAMING_TOKENS >= model.window:
            # Pattern from hermes-agent@0a374d167 agent/context_compressor.py:_effective_input_window (L2729-2733:
            # the usable input is the window less the output reservation, "or the whole window when the
            # reservation ... leaves nothing"), with changes: Hermes falls back to the whole window and
            # sends; the gateway refuses a request that cannot fit its window with the output limit (02.53), so
            # setup refuses the model that leaves no room for any input, with a fix hint. The numbers are the deploy
            # file's token counts, never a secret.
            yield (
                use.where,
                f"{use.model_id} has a max_output of {model.max_output:,} tokens, which with the "
                f"{FRAMING_TOKENS:,}-token framing allowance is not below its window of {model.window:,} tokens, so "
                "no request could fit its input and its output limit",
                f"in the deploy file, set the model's max_output to its real output limit, or its window to its "
                f"real window: max_output plus {FRAMING_TOKENS:,} must be below window",
            )


def _unpriced(facts: _Facts) -> Iterable[_Found]:
    # The schema requires prices; zero is the only way to write "unpriced", and a spend limit cannot bound it. On the operator's own
    # server (`server: ollama` or `vllm`) nobody charges per token: 0 is the price, and there is no spend to bound.
    if facts.env != _PROD:
        return
    for use in facts.uses:
        if use.found is None or use.found.provider.server != "gateway":
            continue
        if use.found.model.prices.input == 0 and use.found.model.prices.output == 0:
            yield (
                use.where,
                f"{use.model_id} is unpriced in prod: its input and output prices are both 0, so no spend limit "
                "can bound it",
                "register the model's real input and output prices in the deploy file, or pick a priced model",
            )


def _cache_unchecked(facts: _Facts) -> Iterable[_Found]:
    # `on` sends cache markers to a route whose reading of them nobody saw. reference's switch has no such
    # gate; the recorded check
    # is 's, in `price_date`'s form (`DeployModelSpec.cache_checked`).
    for use in facts.uses:
        if use.found is not None and use.found.model.cache == "on" and use.found.model.cache_checked is None:
            yield (
                use.where,
                f"{use.model_id} has cache: on, but no check that its route reads the cache markers is recorded",
                "run one conversation of two turns on the model and see the second turn's usage report cache reads; "
                "then record that date as cache_checked on the model in the deploy file. Until then, set cache: "
                "auto or off",
            )


_ECHO_IGNORED = {
    "local": "it runs on a local server (ollama, vllm), whose reasoning is never sent back",
    "claude": "it is typed claude (the anthropic wire, or a Claude model's name), whose signed thinking goes back by "
              "its own rule",
    "gemini": "it is a Gemini model, which gets its tool calls' thought signatures back and no reasoning field",
}
"""Why `gateway.provider_type` types a model that sets `reasoning_echo` as something other than `reasoning_content`."""


def _echo_unsupported(facts: _Facts) -> Iterable[_Found]:
    # `reasoning_echo` (Hermes's `model.reasoning_echo`) only turns the echo on, for a model the type
    # table leaves on the `openai` side. A `local`, `claude` or `gemini` model is typed before the opt-in is read
    # (`provider_types.provider_type`), so the flag would change nothing, and nobody would see that. Asking
    # `provider_type` itself, with the opt-in on, keeps this rule and the build on one order.
    for use in facts.uses:
        found = use.found
        if found is None or not found.model.reasoning_echo:
            continue
        kind = provider_type(
            found.provider.wire, found.model_name, found.provider.server, found.provider.base_url, reasoning_echo=True
        )
        if kind != "reasoning_content":
            yield (
                use.where,
                f"{use.model_id} has reasoning_echo: true, which would do nothing: {_ECHO_IGNORED[kind]}",
                "remove reasoning_echo from the model in the deploy file: it only turns on sending a model's "
                "reasoning back in reasoning_content, for a model that is neither Claude nor Gemini, on an openai "
                "wire served by a gateway",
            )


_SPEND_HINTS = {
    "budget.mode": "use mode: brake; ceiling is not built until it ships (design section 9.2)",
    "budget.per_run": "set budget.per_run to a finite amount in the budget's currency; every environment needs one",
    "budget.currency": "set budget.currency, the currency of the models' prices (USD, say); every environment needs it",
    "budget.per_deployment_day": (
        "set budget.per_deployment_day to a finite amount in the budget's currency; only dev may go without"
    ),
}


def _spend(facts: _Facts) -> Iterable[_Found]:
    for problem in check_spend(facts.spec.budget, facts.env):
        where = problem.partition(":")[0]
        if not where.startswith("budget"):
            where = "budget"
        yield where, problem, _SPEND_HINTS.get(where, "see design section 9.1 for the spend limits an environment needs")


# An answer's cap admits the gateway's own retry once after a failure whose billing is unknown: PROPOSED, see
# docs/REFERENCE-PARAMETERS.md ("retry floor").
RETRY_FLOOR_BOUNDS = 2
RETRY_FLOOR_RULE = "budget-retry-floor"


def first_request_tokens(spec: AgentSpec, bindings: Sequence[Binding]) -> int:
    """The gateway's own estimate (`events.estimate`) of the agent's first request with no history: its instructions, each
    of its tool definitions (name, description and argument schema, as `estimate._tool_tokens` counts one) and the gateway's
    framing allowance. A floor: the platform's own layers and a capability's tools add to it, and so does every turn."""
    import inspect
    import json
    from agentogami.kernel.events.estimate import estimate_tokens_rough
    # the schema as compact JSON with its non-ASCII text kept, as the estimator's own `_json` writes it
    tools = sum(estimate_tokens_rough(binding.spec.name + (inspect.getdoc(binding.fn) or "") + json.dumps(
        binding.spec.input_model.model_json_schema(), ensure_ascii=False, separators=(",", ":"))) for binding in bindings)
    return estimate_tokens_rough(spec.instructions or "") + tools + FRAMING_TOKENS


def retry_floor(spec: AgentSpec, main: ResolvedRole, bindings: Sequence[Binding]) -> tuple[int, int]:
    """(the least per-answer cap, the first request's bound), in micro-units of the main model's currency: the bound is the
    gateway's own (`request_bound` for the main role's model and output limit) of `first_request_tokens`, and the cap is
    `RETRY_FLOOR_BOUNDS` of it, rounded up to the cent so it can be said. One function for every place a cap is checked."""
    bound = request_bound(Prices(**main.model.prices.model_dump()), main.max_output_tokens)(
        first_request_tokens(spec, bindings), None).amount
    cent = 10_000
    return -(-(RETRY_FLOOR_BOUNDS * bound) // cent) * cent, bound


def retry_floor_gap(spec: AgentSpec, deploy: DeploySpec, *, client_root=None) -> tuple[str, str, str] | None:
    """(the spec's cap, the least cap, the currency) as amounts a person reads ("0.05", "0.35", "USD") when its per-answer cap
    is below `retry_floor`, else None. The same numbers as the `budget-retry-floor` refusal, read for a page and the Next line."""
    from decimal import Decimal
    from agentogami.kernel.compose.tools import gather_bindings
    budget, cap = spec.budget, spec.budget.per_run_micro
    main = next((use.found for use in _uses(spec, deploy) if use.where == f"models.{MAIN_ROLE}" and use.found is not None), None)
    if main is None or cap is None or budget.currency != main.model.prices.currency:
        return None
    bindings, _ = gather_bindings(spec.tools.modules, _client_root=client_root)
    least, bound = retry_floor(spec, main, bindings)
    if cap >= RETRY_FLOOR_BOUNDS * bound:
        return None
    shown = f"{(Decimal(cap) / 1_000_000).normalize():f}"
    shown = shown + "0" * (2 - len(shown.partition(".")[2])) if "." in shown else shown + ".00"
    return shown, _money(least), budget.currency


def answer_need(spec: AgentSpec, deploy: DeploySpec, *, client_root=None) -> Cost | None:
    """The least one answer of this agent needs to be admitted and finish (`retry_floor`'s cap: `RETRY_FLOOR_BOUNDS` of its
    first request's bound, in the main model's currency), or None when the spec has no resolved main model. A host compares
    it with the room a day row has left before it starts work that will not finish (a self-test)."""
    from agentogami.kernel.compose.tools import gather_bindings
    main = next((use.found for use in _uses(spec, deploy) if use.where == f"models.{MAIN_ROLE}" and use.found is not None), None)
    if main is None:
        return None
    bindings, _ = gather_bindings(spec.tools.modules, _client_root=client_root)
    least, _ = retry_floor(spec, main, bindings)
    return Cost(amount=least, currency=main.model.prices.currency)


def _money(micro: int) -> str:
    return f"{micro / 1_000_000:.2f}"


def _retry_floor(facts: _Facts) -> Iterable[_Found]:
    budget = facts.spec.budget
    main = next((use.found for use in facts.uses if use.where == f"models.{MAIN_ROLE}" and use.found is not None), None)
    cap = budget.per_run_micro
    if main is None or cap is None or budget.currency != main.model.prices.currency:
        return   # no main model, no cap or another currency: `main-role`, `model-unresolved`, `spend` and `currency` say so
    least, bound = retry_floor(facts.spec, main, facts.bindings)
    if cap < RETRY_FLOOR_BOUNDS * bound:
        currency = budget.currency
        yield (
            "budget.per_run",
            f"each answer needs a cap of at least {currency} {_money(least)}: every model call reserves at least {currency} "
            f"{_money(-(-bound // 10_000) * 10_000)}, more as the conversation grows, until the provider reports its cost",
            f"propose max_cost_usd {_money(least)} or more on the build card; the client decides the cap",
        )


def _zero_deadline(facts: _Facts) -> Iterable[_Found]:
    # `RootScopeBinding` refuses a deadline that is not positive (policy/root.py `__post_init__`), when the host
    # builds it at boot (02.42, C10); this rule says so at `validate`. A profile with no file says nothing here:
    # `profile` has refused it.
    if facts.profile is None:
        return
    if facts.profile.run_limits(facts.spec).deadline_s <= 0:
        yield (
            "limits.per_run.deadline",
            "the run deadline is 0, so a run would have no time at all, and the host's root scope refuses it",
            "set limits.per_run.deadline to a duration above 0 (30m, say), or leave it out for the profile's default",
        )


_DESIGNED_PROFILES = ("assist", "act")
"""W11c: the profiles the brain's designer gives an agent; only these get helpers (`hosts/designed_delegation.py`)."""


def _designed_helpers(facts: _Facts) -> Iterable[_Found]:
    """W11c (amending 's dev-only limit; design 10.4, 9.4): a designed agent's helpers. The spec lists only
    helpers (name, description, instructions) and `limits.max_depth: 1`; the host derives each helper's child spec from
    the parent it serves, pins it exactly and fixes the limits (`hosts/designed_delegation.py`), in every environment."""
    item = facts.capabilities.get("delegation")
    if item is None or item.problems or facts.spec.profile.value not in _DESIGNED_PROFILES or facts.profile is None:
        return
    config = item.config
    if config.allowed_specs or config.max_concurrent is not None or config.sublimit is not None or config.timeout_s is not None:
        yield ("capabilities.delegation", "a designed agent's helpers are pinned and limited by the platform, never by hand",
               "list only helpers (name, description, instructions); leave allowed_specs, max_concurrent, sublimit and "
               "timeout_s out")
        return
    depth = facts.profile.run_limits(facts.spec).max_depth
    if not config.helpers and depth == 0:
        return  # the catalog's disabled defaults (no helpers, depth 0): nothing is delegated, as before W11c
    if not config.helpers:
        yield ("capabilities.delegation.helpers", "the agent hands work to helpers but lists none",
               "add a helper with a name, what it is for and its instructions, or take the capability out")
    for index, helper in enumerate(config.helpers):
        if helper.tools:
            yield (f"capabilities.delegation.helpers.{index}.tools",
                   f"the helper {helper.name!r} names its own tools; a helper uses the agent's own tools", "leave tools out")
        if not helper.description.strip() or not helper.system_prompt.strip():
            yield (f"capabilities.delegation.helpers.{index}",
                   f"the helper {helper.name!r} needs what it is for (description) and its instructions",
                   "give both in plain words")
        if not all(char.isascii() and (char.isalnum() or char in "-_") for char in helper.name):
            yield (f"capabilities.delegation.helpers.{index}.name",
                   f"the helper name {helper.name!r} may hold only letters, digits, dashes and underscores",
                   "rename the helper")
    if depth != 1:
        yield ("limits.max_depth",
               f"helpers go exactly one level deep (a helper never has helpers of its own), and the agent says {depth}",
               "set limits.max_depth to 1")


def _delegation_depth(facts: _Facts) -> Iterable[_Found]:
    if facts.profile is None:
        return
    depth = facts.profile.run_limits(facts.spec).max_depth
    if depth == 0:
        return
    configured = [facts.capabilities.get(name) for name in ("delegation", "deep_search")]
    item = facts.capabilities.get("delegation")
    designed = (facts.spec.profile.value in _DESIGNED_PROFILES and item is not None
                and not getattr(item.config, "allowed_specs", ()))   # hand pins are the dev research path's
    if designed:
        pass  # W11c: `designed-helpers` says what a designed agent's helpers need, in every environment
    elif (facts.env != "dev" or facts.spec.profile.value != "research"
            or not any(item is not None and not item.problems and getattr(item.config, "allowed_specs", ())
                       for item in configured)):
        yield ("limits.max_depth", "positive depth requires explicit dev research delegation, or helpers on a designed "
               "agent (capabilities.delegation.helpers)",
               "use the unverified candidate with exact child pins, add helpers, or set depth to0")
    if depth > facts.deployment_max_depth:
        yield ("limits.max_depth", "delegation depth exceeds trusted deployment max_depth",
               "narrow the parent depth or explicitly review the deployment delegation ceiling")


def _execute(facts: _Facts) -> Iterable[_Found]:
    unbacked = []   # A capability's own EXECUTE tools that this host's execution binding does not run
    for binding in facts.bindings:
        # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
        # toolsets.py:_HERMES_WEBHOOK_SAFE_TOOLS, with changes: makes
        # the boundary every EXECUTE declaration and defaults to customer.
        if binding.spec.effect is EffectClass.EXECUTE and facts.spec.audience != "internal":
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} requires an explicitly internal audience",
                "customer-facing agents cannot expose EXECUTE tools (04.59)",
            )
        elif binding.spec.effect is EffectClass.EXECUTE and not (
            isinstance(facts.execution, _ExecutionBinding)
            and facts.execution.permits(binding.spec.name, facts.env)
            and facts.profile is not None and facts.profile.approvals
        ):
            if facts.contributed_by is not None and facts.profile is not None and facts.profile.approvals:
                unbacked.append(binding.spec.name)
                continue
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} needs a trusted execution backend for {facts.env} and an execution-capable profile",
                "bind an isolated backend through the host under act/operator; local requires explicit dev selection (I14)",
            )
    if unbacked:
        # A capability's tools, checked by the build and by the design check (`Composer.validate_build`) in these
        # words: what is missing, on which side, and what the designer can do. No host setting, path or value is named.
        # Building without it is the stated default; the two
        # options read as equals and Terra took "tell the client" and waited for a backend that never came. No operator is
        # named: a client has none to ask, and a designer told one "sets that up" waited for it.
        owner = facts.contributed_by
        yield (
            f"capabilities.{owner}",
            f"{owner} cannot run on this deployment: it has no execution backend for {', '.join(unbacked)} in {facts.env}",
            f"send remove_capability {owner} and build the agent without it; only if the agent cannot do its job without "
            f"{owner}, tell the client plainly that this installation does not offer it",
        )


def _knowledge_audience(facts: _Facts) -> Iterable[_Found]:
    # Ingest adds pages to the tenant's shared index, so only staff/designer (internal) agents may
    # select it; a customer-audience agent may still search the index through `retrieval`.
    if "knowledge" in facts.capabilities and facts.spec.audience != "internal":
        yield ("capabilities.knowledge", "knowledge ingest requires an explicitly internal audience",
               "customer-facing agents cannot ingest into the shared index; set audience: internal "
               "or use retrieval to search it")


def _exec_capability(facts: _Facts) -> Iterable[_Found]:
    # 05.18: the exec capability contributes EXECUTE tools, which only an explicitly internal agent may
    # carry. Assembly refuses them for a customer audience too (`_execute` on the built parts), but a check that says
    # "ok" to a spec whose build is then refused is not a check, so the audience is read here, as
    # `_knowledge_audience` reads knowledge's. The backend and the profile stay `_execute`'s and `profile.requires`'.
    if "exec" in facts.capabilities and facts.spec.audience != "internal":
        yield ("capabilities.exec", "exec requires an explicitly internal audience",
               "customer-facing agents have no EXECUTE tools (04.59); set audience: internal on an agent "
               "reached only by the client's staff, or take the exec capability out")


_MEMORY_WRITES = frozenset({"memory_write", "memory_edit"})


def _agent_notes(spec: AgentSpec) -> bool:
    """Whether the spec's memory capability has the agent-wide notes (`agent_notes`, off by default)."""
    return dict(spec.capabilities["memory"]).get("agent_notes", False) is not False


def _person_memory_only(facts: _Facts, name: str) -> bool:
    """The memory tool `name` writes only the signed-in person's own folder (`agent_notes` off, the default): their
    profile in the agent's own database, no outside system, no approval. That is the one write an `assist` agent may carry.
    Read from the spec, not from the loaded capabilities: assembly checks a capability's built tools against the spec alone.
    The tools must also be the memory capability's own (`contributed_by`): a tool module's or another capability's tool that
    is merely named memory_write is a write like any other."""
    return (facts.contributed_by == "memory" and "memory" in facts.spec.capabilities and name in _MEMORY_WRITES
            and not _agent_notes(facts.spec))


def _code_sandbox_capability(facts: _Facts) -> Iterable[_Found]:
    # S1 / a built agent's code sandbox is for internal (staff) agents only, read here as
    # `_exec_capability` reads exec's so a check never says ok to a build that assembly refuses. It is never beside
    # `exec`: that is the brain's own per-task sandbox, with its own tools, approvals and backend.
    if "code_sandbox" not in facts.capabilities:
        return
    if facts.spec.audience != "internal":
        yield ("capabilities.code_sandbox", "code_sandbox requires an explicitly internal audience",
               "customer-facing agents have no code sandbox; set audience: internal on an agent "
               "reached only by the client's staff, or take the code_sandbox capability out")
    if "exec" in facts.capabilities:
        yield ("capabilities.code_sandbox", "code_sandbox and exec are never enabled together",
               "a built agent runs code in its own sidecar (code_sandbox); exec is the brain's per-task sandbox: "
               "keep one of them")
    if "tasks" in facts.capabilities:   # review I2: what every delivery door refuses (`hosts/sandbox_service.refusal`)
        yield ("capabilities.code_sandbox", "code_sandbox and tasks are never enabled together",
               "tasks are the brain's own and no delivered agent carries them: take the tasks capability out")


def _memory_capability(facts: _Facts) -> Iterable[_Found]:
    # 05.18: memory_write and memory_edit are WRITE_IDEMPOTENT tools that ask for approval on the tenant
    # folder. Assembly refuses them under a profile that admits neither (`write-under-assist`,
    # `approval-under-assist` on the built parts), so the capability's own prerequisite is read here and a check
    # never says ok to a spec whose build is then refused.
    # Only the agent-wide notes (`agent_notes`) write under approval; a person's own memory needs neither.
    if "memory" not in facts.capabilities or facts.profile is None:
        return
    if not _agent_notes(facts.spec):
        return
    if EffectClass.WRITE_IDEMPOTENT not in facts.profile.effects or not facts.profile.approvals:
        yield ("capabilities.memory",
               f"memory's tools write under approval, and the {facts.spec.profile.value} profile does not admit that",
               "use the act profile (it admits writes and approvals; meet its deployment requirements), or take the "
               "memory capability out")


def _write_under_assist(facts: _Facts) -> Iterable[_Found]:
    if facts.profile is None:
        return
    for binding in facts.bindings:
        effect = binding.spec.effect
        if _person_memory_only(facts, binding.spec.name):
            continue  # The person's own profile, in the agent's own database
        if effect in _WRITES and effect not in facts.profile.effects:
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} is a {effect.value} tool, and the {facts.spec.profile.value} profile does "
                "not admit that effect class",
                "take the tool's module out of tools.modules, or use the act profile (it admits writes; meet its "
                "spec 03 deployment requirements and declare a fixture for every write tool)",
            )


def _unclassified_under_assist(facts: _Facts) -> Iterable[_Found]:
    if facts.profile is None or EffectClass.UNKNOWN in facts.profile.effects:
        return
    for binding in facts.bindings:
        if binding.spec.effect is EffectClass.UNKNOWN:
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} is unclassified (effect unknown): every call of it asks for approval "
                f", and the {facts.spec.profile.value} profile admits no unclassified tool, so it could "
                "never run",
                "give the tool's ToolSpec its real effect class, or use the act profile (it admits unclassified "
                "tools under approval; meet its spec 03 deployment requirements)",
            )


# The capabilities whose tools are all reads (`retrieval`'s search, `web`, `deep_search`): an agent with only these, and no
# connector, has no tool a policy approval could be about except its own module tools.
_READ_ONLY_CAPABILITIES = frozenset({"retrieval", "web", "deep_search"})


def _approval_under_assist(facts: _Facts) -> Iterable[_Found]:
    if facts.profile is None or facts.profile.approvals:
        return
    profile = facts.spec.profile.value
    # E2E golden bakery (D5): a built agent carries its deployment's policy, whose approvals are about the DEPLOYMENT's tools
    # (the brain's: brain.build_agent, create_task ...). For an agent whose every tool is a read, a rule for a tool it does
    # not have never fires, so it is no reason to refuse `assist` and force `act` on a read-only FAQ bot. Any other agent
    # (a connector, or a capability that can write) keeps the refusal: its tools are not known until assembly.
    # W11c: a designed agent's helpers (`delegation`) carry the agent's own tools and policy, so they add no tool a rule is
    # about; the dev research stack's explicit pins are not a designed agent's and keep the refusal.
    designed = profile in _DESIGNED_PROFILES and "delegation" in facts.capabilities and not getattr(
        facts.capabilities["delegation"].config, "allowed_specs", ())
    reads_only = (set(facts.spec.capabilities) - ({"delegation"} if designed else set()) <= _READ_ONLY_CAPABILITIES
                  and not facts.spec.mcp)
    own = {binding.spec.name for binding in facts.bindings}
    for action in facts.spec.policy.approvals:
        if reads_only and action not in own:
            continue
        yield (
            f"policy.approvals.{action}",
            f"policy asks for an approval of {action}, and the {profile} profile admits none in stage 2",
            "remove the approval rule, or use the act profile (it admits approvals; meet its spec 03 "
            "deployment requirements)",
        )
    for binding in facts.bindings:
        if not isinstance(binding.spec.approval, ApprovalNever):
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} asks for approval ({binding.spec.approval.kind}), and the {profile} profile "
                "admits none, so every call of it would be denied",
                "set the tool's approval to NEVER (a read needs none), or use the act profile (it admits "
                "approvals; meet its spec 03 deployment requirements)",
            )


def _write_without_reviewer(facts: _Facts) -> Iterable[_Found]:
    """A tool that is not a read and asks for approval needs a policy approval entry whose reviewer
    role exists in `policy.roles` when the spec declares any (a customer-audience agent's also excludes the requester), so a designed write
    that nobody can approve is refused at design time, not at the first call (`policy.evaluation` otherwise
    fails it closed with "required approval has no configured reviewer policy").

    "Asks" is what dispatch asks: an `UNKNOWN` effect on every call and an `ApprovalAlways` tool. A write
    whose own rule is `never` asks nobody (the brain's workspace records), and an `ApprovalWhen` tool may take a
    reviewer default the trusted host supplies (04.41), which a static check cannot see; neither is refused here.
    Under a profile that admits no approval, `write-under-assist` and `approval-under-assist` already say so."""
    if facts.profile is not None and not facts.profile.approvals:
        return
    policy = facts.spec.policy
    yield from _client_mcp_write_reviewer(facts)
    if "email" in facts.capabilities:
        # The email capability's send is a connector write; its tool is built only at compose, so it is named here
        from types import SimpleNamespace
        yield from _connector_write_reviewer(facts, SimpleNamespace(name=EMAIL_TOOL))
    connector_writes = _connector_writes(facts.bindings)
    for binding in (*facts.bindings, *_declared_bindings(facts)):
        tool = binding.spec
        if tool.name in connector_writes:
            # WR1: a connector write asks on every call, and its reviewer is the policy's one `connector.write` rule
            # (compose hands it to the host-default port), never a rule under the tool's own name
            yield from _connector_write_reviewer(facts, tool)
            continue
        if not needs_reviewer_rule(tool):
            continue
        where = f"policy.approvals.{tool.name}"
        entry = policy.approvals.get(tool.name)
        if entry is None:
            yield (
                where,
                f"{tool.name} is {tool.effect.value} and policy.approvals has no entry for it, so no reviewer "
                "could ever approve its call",
                f"add policy.approvals.{tool.name}.reviewers.role naming a role declared in policy.roles",
            )
            continue
        role = entry.reviewers.role
        # A spec with no roles narrows nothing (`policy.scopes_for`): the reviewer's role then comes from
        # the deploy file's token alone, and there is no declared set for it to be missing from.
        if policy.roles and role not in policy.roles:
            yield (
                f"{where}.reviewers.role",
                f"the reviewer role {role} of {tool.name} is not declared in policy.roles",
                f"declare {role} in policy.roles, or name a role that is declared",
            )
        if facts.spec.audience != "internal" and not entry.reviewers.not_requester:
            yield (
                f"{where}.reviewers.not_requester",
                f"{tool.name} is called by a customer-facing agent and its reviewer rule lets the requester "
                "approve their own call",
                "set not_requester: true on the reviewer rule",
            )


def needs_reviewer_rule(tool) -> bool:
    """Whether `write-without-reviewer` asks a `policy.approvals.<tool>` rule for this ToolSpec: a tool that is not a read and
    asks on every call (an unknown effect, or an `always` rule). The export derives its rules by this same test."""
    return tool.effect is not EffectClass.READ and (tool.effect is EffectClass.UNKNOWN or isinstance(tool.approval, ApprovalAlways))


@dataclass(frozen=True)
class _Declared:
    """A tool a capability declares it builds (`spec` only: nothing here can run it)."""
    spec: Any


def _declared_bindings(facts: _Facts) -> tuple[_Declared, ...]:
    """The tools each enabled capability declares it builds (`descriptor.declared_tools(config, customer_facing=...)`,
    read without any host handle), so the reviewer rule of a capability's own write is checked here, before any host binds the
    capability, by the same rule the served assembly applies to the built tools (`_contributed_tools`). A capability that declares
    nothing adds nothing; the assembly's check stays the backstop. Not for the assembly's own call (`contributed_by`), which checks
    the built tools themselves."""
    if facts.contributed_by is not None:
        return ()
    found = []
    for item in facts.capabilities.values():
        declare = getattr(item.descriptor, 'declared_tools', None)
        if not callable(declare) or item.config is None or item.problems:
            continue
        found.extend(_Declared(spec) for spec in declare(item.config, customer_facing=facts.spec.audience != 'internal'))
    return tuple(found)


def _client_mcp_write_reviewer(facts: _Facts) -> Iterable[_Found]:
    """Item C (WR1/): a write of a server the client connected has the connector writes' one reviewer rule."""
    from types import SimpleNamespace
    from agentogami.kernel.compose.mcp import mcp_prefixed_tool_name
    for server in sorted(set(facts.client_mcp) & set(facts.spec.mcp)):
        for raw, entry in sorted(facts.spec.mcp[server].allow.items()):
            if entry.effect is not EffectClass.READ:
                yield from _connector_write_reviewer(facts, SimpleNamespace(name=mcp_prefixed_tool_name(server, raw)))


def _connector_write_reviewer(facts: _Facts, tool) -> Iterable[_Found]:
    """WR1 ((2) for connector writes): the policy's `connector.write` rule must exist and name a declared role.
    A customer-facing agent's requester is excluded by compose itself (it narrows the rule), so no flag is asked for."""
    policy, where = facts.spec.policy, f"policy.approvals.{CONNECTOR_WRITE_RULE}"
    entry = policy.approvals.get(CONNECTOR_WRITE_RULE)
    if tool.name in policy.approvals:
        # WR1 review 1: a rule under the write's own name would be taken instead of `connector.write` (policy.evaluate
        # reads the tool's own rule first), skipping the customer override, and the export would drop it later
        yield (f"tools.{tool.name}", f"the connector write {tool.name} has the name of an approval rule this deployment "
               "already has for another tool, so it cannot get the connector writes' reviewer",
               f"give the operation another name (its operationId in the OpenAPI document, or the path in the curl line, "
               f"so the tool is not called {tool.name}) and propose the connector again; for a custom tool, name the "
               "tool differently and propose the next version")
    if entry is None:
        yield (where, f"{tool.name} changes data through a connector or a custom tool and policy.approvals has no {CONNECTOR_WRITE_RULE} "
               "rule, so no reviewer could ever approve its call",
               f"add policy.approvals.{CONNECTOR_WRITE_RULE}.reviewers.role naming a role declared in policy.roles")
    elif policy.roles and entry.reviewers.role not in policy.roles:
        yield (f"{where}.reviewers.role", f"the reviewer role {entry.reviewers.role} of connector writes is not declared "
               "in policy.roles", f"declare {entry.reviewers.role} in policy.roles, or name a role that is declared")


def _reconcilable_lookup(facts: _Facts) -> Iterable[_Found]:
    for binding in facts.bindings:
        if binding.spec.effect is EffectClass.WRITE_RECONCILABLE and binding.spec.lookup_outcome is None:
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} is write_reconcilable but declares no lookup_outcome, so a lost response "
                "could not be reconciled",
                "give its ToolSpec a lookup_outcome that asks the destination whether the write happened, or "
                "classify the tool write_unsafe",
            )


def _write_resource_key(facts: _Facts) -> Iterable[_Found]:
    for binding in facts.bindings:
        # EXECUTE was wholly unavailable before 03.22. Once a trusted backend
        # admits it, its destination needs the same write fence as every write.
        bound_execution = (binding.spec.effect is EffectClass.EXECUTE
            and isinstance(facts.execution, _ExecutionBinding)
            and facts.execution.permits(binding.spec.name, facts.env))
        if (binding.spec.effect in _WRITES or bound_execution) and binding.spec.resolve_resource is None:
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} writes but declares no resolve_resource, so two writes to one destination "
                "could not be told apart or serialized",
                "give its ToolSpec a resolve_resource that returns system:kind:id, or the coarse system",
            )


def _idempotency_window(facts: _Facts) -> Iterable[_Found]:
    """/ spec 03 section 4.2: resend safety needs declared retention."""
    for binding in facts.bindings:
        if binding.spec.effect is EffectClass.WRITE_IDEMPOTENT and binding.spec.idempotency_window_s is None:
            yield (
                f"tools.{binding.spec.name}",
                f"{binding.spec.name} is write_idempotent but declares no idempotency_window_s",
                "declare the destination's known retention window, or classify the tool write_unsafe",
            )


def _typed_answer(facts: _Facts) -> Iterable[_Found]:
    """A typed answer (`AgentSpec.output`): its schema is a valid JSON Schema, and it is not used with the answer signal line
    or a reply tool, which both change the answer's text after the output check read it (`context/typed_answer.py`)."""
    output = facts.spec.output
    if output is None:
        return
    for problem in schema_problems(output):
        yield ("output.schema", f"the answer schema is not a valid JSON Schema (Draft 2020-12): {problem}",
               "fix the schema so it checks against the JSON Schema meta-schema")
    if facts.spec.answer_signals:
        yield ("output", "a typed answer cannot be used with answer_signals: the signal line would be added to the JSON",
               "turn answer_signals off, or take output out")
    for binding in facts.bindings:
        if binding.spec.reply:
            yield (f"tools.{binding.spec.name}",
                   f"a typed answer cannot be used with the reply tool {binding.spec.name}: its text would be placed into the JSON",
                   "take reply off this tool, or take output out")


def _tools_import(facts: _Facts) -> Iterable[_Found]:
    for problem in facts.import_problems:
        yield (
            "tools.modules",
            problem,
            "fix the module named, or take it out of tools.modules: each module must import and declare a "
            "@tool(ToolSpec) tool or a legacy tool, tool names are unique and not the kernel's own (read_artifact), "
            "and at most one function is @volatile",
        )


def _token_account(facts: _Facts) -> Iterable[_Found]:
    for index, token in enumerate(facts.tokens):
        if token.account == CLIENT_WIDE_TENANT:
            yield (
                f"identity.tokens.{index}.account",
                f"the account {CLIENT_WIDE_TENANT!r} is reserved for the client-wide rows, so no principal can hold it",
                "name the person's own account",
            )


def _token_duplicate(facts: _Facts) -> Iterable[_Found]:
    # Pattern from hermes-agent@0a374d167 hermes_cli/config.py:validate_config_structure (L1228-1267: each issue
    # names where it is), with changes: the entry is named by its index, never by a value of the deploy file.
    first: dict[tuple[str, str], int] = {}
    for index, token in enumerate(facts.tokens):
        earlier = first.setdefault((token.account, token.user), index)
        if earlier != index:
            yield (
                f"identity.tokens.{index}",
                f"entries {earlier} and {index} name one account and user: two tokens would map to one principal",
                "keep one entry per account and user; to rotate a token, change its secret's value and restart",
            )


def _embedding_role(facts: _Facts) -> Iterable[_Found]:
    """04.83 first wire only; never silently ignore an unsupported chain."""
    for use in facts.uses:
        if use.role != "embedding" or use.found is None:
            continue
        if use.found.provider.wire != "openai":
            yield (use.where, "embedding requires an OpenAI-compatible provider",
                   "configure the embedding role on a declared openai wire")
        if ".fallback." in use.where:
            yield (use.where, "embedding fallbacks are not supported",
                   "configure one embedding model; each batch is one admitted attempt")


def _internal_channels(facts: _Facts) -> Iterable[_Found]:
    # Hermes toolsets.py:_HERMES_WEBHOOK_SAFE_TOOLS separates untrusted
    # surfaces. Here the trusted deployment declares each attached transport.
    if facts.spec.audience == "internal" and any(
            channel not in {"authenticated_api", "cli"} for channel in facts.channels):
        yield ("channels", "Internal agents require authenticated private channels.",
               "Remove customer channels from this deployment.")


_RULES: _Table = (
    ("internal-channels", _internal_channels),
    ("profile", _profile),
    ("act-requirement", _act_requirements),
    ("mcp-resource", _mcp_rule("mcp-resource")),
    ("mcp-lookup", _mcp_rule("mcp-lookup")),
    ("mcp-ref-arg", _mcp_rule("mcp-ref-arg")),
    ("mcp-idempotency-window", _mcp_rule("mcp-idempotency-window")),
    ("mcp-approval", _mcp_approval),
    ("mcp-name", _mcp_names),
    ("mcp", _mcp),
    ("capabilities", _capabilities),
    ("skills", _skills),
    ("instructions-file", _instructions_file),
    ("main-role", _main_role),
    ("model-unresolved", _model_unresolved),
    ("embedding-role", _embedding_role),
    ("max-output", _max_output),
    ("currency", _currency),
    ("tasks-principal-budget", _tasks_principal_budget),
    ("window-floor", _window_floor),
    ("output-fills-window", _output_fills_window),
    ("unpriced", _unpriced),
    ("cache-unchecked", _cache_unchecked),
    ("echo-unsupported", _echo_unsupported),
    ("spend", _spend),
    ("zero-deadline", _zero_deadline),
    ("delegation-depth", _delegation_depth),
    ("designed-helpers", _designed_helpers),
    ("execute", _execute),
    ("knowledge-audience", _knowledge_audience),
    ("exec-capability", _exec_capability),
    ("code-sandbox-capability", _code_sandbox_capability),
    ("memory-capability", _memory_capability),
    ("write-under-assist", _write_under_assist),
    ("unclassified-under-assist", _unclassified_under_assist),
    ("approval-under-assist", _approval_under_assist),
    ("write-without-reviewer", _write_without_reviewer),
    ("reconcilable-lookup", _reconcilable_lookup),
    ("idempotency-window", _idempotency_window),
    ("write-resource-key", _write_resource_key),
    ("tools-import", _tools_import),
    ("typed-answer", _typed_answer),
    ("token-account", _token_account),
    ("token-duplicate", _token_duplicate),
)

# The retry floor is a warning of every report, so a built agent below it keeps serving (no refusal at serve time); the
# design and build paths refuse it through `with_retry_floor`.
_WARNINGS: _Table = (
    ("profile-unverified", _profile_unverified), (RETRY_FLOOR_RULE, _retry_floor), ("ollama-window", _ollama_window),
)


def with_retry_floor(report: ValidationReport) -> ValidationReport:
    """`report` with its retry-floor warning as a refusal: the one function the design and build paths (`check_spec`, the
    designer's batches, where a draft's dials are set, and the build card) judge a draft's cap with. Serving never calls it."""
    floor = tuple(item for item in report.warnings if item.rule == RETRY_FLOOR_RULE)
    if not floor:
        return report
    return report.model_copy(update={"refusals": (*report.refusals, *floor),
                                     "warnings": tuple(item for item in report.warnings if item.rule != RETRY_FLOOR_RULE)})
