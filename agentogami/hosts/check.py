"""`agentogami check`: the report on a client's folder (work items 02.46 and 02.46 part 2; runtime-hosts.md section 2
rows 02.46 and 02.49 ("`check` reports an unresolvable reference without printing any value"), section 6 T02.46;
design section 4.5 L353, section 12.2 L1212-1223, the CLI table section 12.3 L1265, section 12.7 L1324: "`agentogami
check --json` serves as the headless validation gate").

Run from the client's root, `check_client(root, env)` holds the findings in one record, `CheckReport`:

1. **The files.** `agent.yaml` and `deploy/<env>.yaml` are read with compose's own loaders (the real load path, not
   a second parser). A file that exists and does not load (YAML syntax, the schema, a refused value) is a finding,
   not a failure to run: one `load` refusal for each line the loader gives, so a tool reading `--json` gets the
   loader's refusals as a report. Both files are read, so both are reported at once. A deploy file whose
   `environment:` is not the `--env` that names it is an `environment` refusal naming both: `validate` reads the
   file's own `environment`, so a `deploy/prod.yaml` that says `environment: dev` would skip prod's rules.
2. **Compose's report.** `validate(spec, deploy, catalog=CATALOG)` gives the `ValidationReport`: every refusal at
   once, and the warnings; `CATALOG` is the capability catalog (04.01), whose ids tell an unknown capability from a
   known one. `validate` imports the spec's `tools.modules` to look at their tools, so the client's root and its
   `src/` folder (the layout of `agentogami new`, design section 12.1 L1155: `src/acme_agent/tools`) are put on
   `sys.path` for that step, as an installed client package would be, and the modules it imported from the client
   are taken out of `sys.modules` again afterwards.
3. **The composition report.** When both files loaded and nothing refused (no file refusal, no validation refusal),
   `CompositionSummary`: the profile, the capabilities, each tool with its effect class, approval rule and whether it
   declares a resource key, the policy's approvals, the limits a root run gets, the spend settings and what is
   unverified (design section 12.3 L1265). It is built from what `validate` read, in the same import step, and is
   absent otherwise, never half-built. It is not compose's `CompositionReport` (02.93): that describes an agent
   `assemble` has built, and `assemble` reads the spec snapshot from the database and resolves the provider keys
   (secret values) to build the model clients, so `check`, which opens no database and holds no secret value, cannot
   make one; and it lacks the effect classes, approvals, limits and spend.
4. **The client import rules.** `scan_client(root)`: only `agentogami.api` is imported, `agentogami.*` is never
   monkeypatched, and no `pydantic_ai` agent or model is imported (design section 4.5 L353).
5. **The secret references.** Every `SecretRef` the deploy file holds is resolved through the `SecretResolver`
   port (the environment adapter by default). A reference is reported by where it sits, its name and its status,
   `resolved` or `unresolvable` with the kind of failure; for the environment adapter, also the variable to set.
   The value is dropped where it is read: it is never held in the report, never logged and never printed, and
   neither is its length or any part of it. A resolver that fails in a way the port does not define is
   `unresolvable` with the kind `internal`, and its error's text is dropped, since that text may carry the
   value.

The check opens no database, makes no network call and no model call. Only a file it needs that is missing is a
`CheckError` (the CLI exits 2): without it there is nothing to report on. Every line of a refusal is the loader's,
which names a line or a field and never quotes the file's text.

Steps 2 and 3 are `check_agent(spec, deploy, refused)`, which takes the two records in memory and gives a
`SpecReport` (`ok`, `refusals`, `validation`, `composition`). The brain's `check_spec` (work item 02.03,
`clients/brain/src/brain/draft_check.py`) checks a draft with it, so its report and `check --json`'s are built by the same
code; `check_client` puts the parts it holds into `CheckReport`, whose JSON is unchanged.

05.33 (product-ux.md C10, check 6; design section 9.1): the host accepts Chat/Work on every start, so
`check_agent` warns if the deploy file omits `budget.principal_day`. This readiness finding does not refuse
the client or alter compose validation; configured principal allowances already apply across modes.

Pattern from hermes-agent@0a374d1674 hermes_cli/plugin_dev.py:doctor_plugin (L335-395) and `DoctorReport`
(L172-204): the real load path, a load failure a finding in the report (L391-392, `except _DoctorLoadError`),
findings collected in one report with an `ok`, and a text form that shows what was loaded beside the findings (L191-204,
the manifest and the registrations), with changes: the report is a frozen pydantic record that serialises to JSON
(Hermes's text form only); no second runtime to build, since compose is the load path; and a missing file is not a
finding here but exit 2 (Hermes reports a missing plugin path as an error finding, L338-342). The `sys.modules` restore
is `plugin_dev.py:_doctor_runtime` (L62-66 and L122-124: note the module names before, drop the ones the load added
afterwards), keyed on the file the module came from instead of a name prefix. A resolver that fails unexpectedly is
contained as `internal` as agent/secret_sources/registry.py:_fetch_with_timeout does (L251-252), with a change: Hermes
puts the exception's text into the error (`f"fetch raised {type(exc).__name__}: {exc}"`), here the text is dropped.
"""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, computed_field

from agentogami.kernel.compose.validation import with_retry_floor  
from agentogami.check_reports import (
    ApprovalSummary, CatalogEntry, CheckReport, CompositionSummary, SecretCheck, SpecReport, ToolSummary,
    _Record, render_json,
)
from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import (
    AgentSpec,
    BudgetSpec,
    EffectClass,
    Profile,
    SecretErrorKind,
    SecretRef,
    SecretResolver,
    SecretUnavailable,
    SpecRejected,
)
from agentogami.kernel.compose import (
    ClientCheck,
    DeploySpec,
    Refusal,
    RunLimitNumbers,
    TokenSpec,
    ValidationReport,
    collect_bindings,
    load_agent_spec,
    load_deploy,
    load_profile,
    scan_client,
    validate,
)
from agentogami.kernel.state.event_loop import run_async

__all__ = [
    "ApprovalSummary",
    "CheckError",
    "CheckReport",
    "CompositionSummary",
    "SecretCheck",
    "SpecReport",
    "ToolSummary",
    "check_agent",
    "check_client",
    "render_json",
    "render_text",
]


_T = TypeVar("_T")


class CheckError(Exception):
    """A file the check needs is missing, so there is no report. `lines` is what to tell the operator, one
    line each; none holds a value."""

    def __init__(self, *lines: str) -> None:
        self.lines = lines
        super().__init__(*lines)


def catalog_view(validation: ValidationReport | None, enabled: Iterable[str]) -> tuple[CatalogEntry, ...]:
    """One view for the CLI and brain, from the exact checked metadata snapshot."""
    selected = set(enabled)
    metadata = {} if validation is None else {item.id: item for item in validation.capabilities}
    unavailable = set() if validation is None else {
        finding.where.removeprefix("capabilities.") for finding in validation.refusals
        if finding.rule == "capabilities"
    }
    return tuple(
        CatalogEntry(id=key, status="disabled") if key not in selected else
        CatalogEntry(**metadata[key].model_dump(), status="unavailable" if key in unavailable else "checked")
        if key in metadata else CatalogEntry(id=key, status="unavailable")
        for key in sorted(set(CATALOG) | selected)
    )


def check_agent(spec: AgentSpec, deploy: DeploySpec, refused: Sequence[Refusal] = (), *, _client_root=None) -> SpecReport:
    """Compose's report on `spec` for `deploy`, and the composition report when neither it nor `refused` (the
    caller's findings) refuses anything. `validate` and the composition report import the spec's `tools.modules`,
    so the caller makes them importable (`check_client` puts the client's root on `sys.path` around the call).
    A design-time check (the brain's `check_spec`, the BuildSpec validation): the retry floor refuses here, not as `agentogami
    check` of a served client (`check_client`), so an agent already built below it keeps serving."""
    from agentogami.hosts.requirements import profile_requirements
    validation = with_retry_floor(validate(spec, deploy, catalog=CATALOG, act_requirements=profile_requirements(spec.profile),
                                           _client_root=_client_root))
    return _checked_report(spec, deploy, validation, refused, _client_root=_client_root)


def _check_agent(spec: AgentSpec, deploy: DeploySpec, refused: Sequence[Refusal] = (), *, _client_root=None,
                 _execution=None) -> SpecReport:
    """`check_agent` plus S2's door binding. Private so `check_agent`'s public signature, which the contract
    surface snapshot pins (spec 01), does not grow a parameter."""
    from agentogami.hosts.requirements import profile_requirements
    validation = validate(spec, deploy, catalog=CATALOG, execution=_execution,
                          act_requirements=profile_requirements(spec.profile), _client_root=_client_root)
    return _checked_report(spec, deploy, validation, refused, _client_root=_client_root)


def _checked_report(spec: AgentSpec, deploy: DeploySpec, validation: ValidationReport,
                    refused: Sequence[Refusal] = (), *, _client_root=None) -> SpecReport:
    """Private host factory for the exact spec just checked by Composer.

    No public prevalidated flag or stored proof: the server calls
    Composer.validate(spec), including fresh skill source checks, each time.
    Standalone check_agent retains its conservative validation above.
    """
    # reference's workspace_entitled checks account
    # readiness for the exposed mode. Here 05.33 requires an advisory budget finding through the existing report.
    if deploy.budget.principal_day is None:
        validation = validation.model_copy(update={"warnings": (*validation.warnings, Refusal(
            rule="mode-principal-budget",
            where="budget.principal_day",
            message="Chat/Work modes are exposed without a principal-day budget; new runs have no aggregate principal spend limit",
            hint=f"set budget.principal_day in deploy/{deploy.environment}.yaml to a finite amount and currency shared by Chat and Work",
        ))})
    # Ported from codex@a956835d codex-rs/features/src/legacy.rs:log_alias,
    # with changes: schema metadata, the existing check warning channel and no
    # aliases/unknown-key acceptance or per-field feature stages (05.42, R4).
    deprecated = tuple(
        Refusal(rule="deprecated-agentspec-field", where=name,
                message=(f"AgentSpec field is deprecated since contract {field.json_schema_extra['x-deprecated-since']}; "
                         "removal requires a later major release"),
                hint="update the AgentSpec before upgrading to a release that removes this field")
        for name, field in type(spec).model_fields.items()
        if name in spec.model_fields_set and field.deprecated
        and isinstance(field.json_schema_extra, dict) and "x-deprecated-since" in field.json_schema_extra
    )
    if deprecated:
        validation = validation.model_copy(update={"warnings": (*validation.warnings, *deprecated)})
    composition = (_composition(spec, skill_pins=validation.skill_pins, _client_root=_client_root)
                   if validation.ok and not refused else None)
    return SpecReport(refusals=tuple(refused), validation=validation, composition=composition,
                      catalog=catalog_view(validation, spec.capabilities))


def check_client(root: Path, env: str, secrets: SecretResolver | None = None, *, update_pins: bool = False) -> CheckReport:
    """The report on the client at `root` for `deploy/<env>.yaml`. `secrets` is the resolver to read the
    references with (the environment adapter by default). Raises `CheckError` when `agent.yaml` or the deploy
    file is missing; a file that exists and does not load is a finding in the report."""
    agent_file = root / "agent.yaml"
    deploy_file = root / "deploy" / f"{env}.yaml"
    if not agent_file.is_file():
        raise CheckError("agent.yaml: not found; run agentogami check from the client's root")
    if not deploy_file.is_file():
        raise CheckError(f"deploy/{env}.yaml: not found; --env {env} names that file in the client's deploy folder")
    refused: list[Refusal] = []
    spec = _loaded(load_agent_spec, agent_file, "agent.yaml", refused)
    if spec is not None:   # The deployment's own models for its roles, as the host loads them (hosts/client.py)
        from agentogami.hosts.client import DeployFileRefused, with_deploy_models
        try:
            spec = with_deploy_models(root, env, spec)
        except DeployFileRefused as problem:
            refused.append(Refusal(rule=problem.rule, where=problem.where, message=problem.message,
                                   hint="fix the place it names in the file beside the deploy file; the host refuses to start until then"))
            spec = None
    deploy = _loaded(load_deploy, deploy_file, f"deploy/{env}.yaml", refused)
    if deploy is not None and deploy.environment != env:
        refused.append(_environment_mismatch(env, deploy.environment))
    if spec is not None and deploy is not None:
        _delivery_finding(root, env, spec, deploy, refused)
        _woocommerce_finding(root, env, spec, deploy, refused)
        _plans_finding(root, env, deploy, refused)
        _deploy_files_finding(root, env, spec, deploy, refused)
        _sandbox_finding(spec, refused)
    validation = composition = None
    resolver = EnvSecretResolver() if secrets is None else secrets
    skill_reviews = (_skill_reviews(spec, deploy, resolver, env, root)
                     if spec is not None and (update_pins or spec.skills) else {})
    catalog = catalog_view(None, () if spec is None else spec.capabilities)
    if spec is not None and deploy is not None:
        with _client_importable(root, spec.tools.modules):
            from agentogami.hosts.code_sandbox import door_binding   # S2: a project built for a door's sidecar
            checked = _check_agent(spec, deploy, refused, _client_root=root, _execution=door_binding(spec, env))
            validation, composition = checked.validation, checked.composition
            if spec.skills:
                from agentogami.kernel.compose.skill_pins import verified_skill_report
                validation = verified_skill_report(validation, skill_reviews)
                composition = (_composition(spec, skill_pins=validation.skill_pins, _client_root=root)
                               if validation.ok and not refused else None)
        catalog = checked.catalog
    client = scan_client(root)
    return CheckReport(
        environment=env,
        file_refusals=tuple(refused),
        validation=validation,
        composition=composition,
        client=client,
        secrets=() if deploy is None else run_async(_resolve_all(resolver, list(_references(deploy)))),
        catalog=catalog,
        mcp_pins=run_async(_pin_reviews(spec, deploy, resolver, env)) if update_pins and spec is not None else {},
        skill_pins=skill_reviews if update_pins else {},
    )


def _skill_reviews(spec, deploy, secrets, env, root):
    from agentogami.kernel.compose.skill_pins import review_skill_pins
    if deploy is None or deploy.environment != env:
        return {str(i): {"status": "unverified", "diagnostic": "Skill deployment unavailable or environment mismatch"}
                for i, _ in enumerate(spec.skills)}
    return review_skill_pins(spec, root=root, env=env, secrets=secrets)


async def _pin_reviews(spec, deploy, secrets, env):
    from agentogami.adapters.mcp.review import propose_pins, unverified

    result = {}
    for server_id, server in sorted(spec.mcp.items()):
        if deploy is None or deploy.environment != env:
            result[server_id] = unverified("MCP deployment unavailable or environment mismatch")
        elif server_id not in deploy.mcp:
            result[server_id] = unverified("MCP server has no deployment binding")
        else:
            result[server_id] = await propose_pins(deploy.mcp[server_id], server_id=server_id,
                                                  allow=server.allow, secrets=secrets)
    return result


def _composition(spec: AgentSpec, *, skill_pins: tuple[dict[str, str], ...] = (), _client_root=None) -> CompositionSummary:
    """The composition report of `spec`, which validated: its tools are imported (so the client's root must be
    importable) and its profile exists."""
    profile = load_profile(spec.profile)
    tools = tuple(
        ToolSummary(
            name=binding.spec.name,
            version=binding.spec.version,
            effect=binding.spec.effect,
            approval=binding.spec.approval.kind,
            declares_resource_key=binding.spec.resolve_resource is not None,
            resource_key=getattr(binding.spec.resolve_resource, "_agentogami_resource_template", None),
        )
        for binding in collect_bindings(spec.tools.modules, _client_root=_client_root)
    )
    approvals = tuple(
        ApprovalSummary(
            action=action,
            role=rule.reviewers.role,
            not_requester=rule.reviewers.not_requester,
            expires_after=rule.expires_after,
        )
        for action, rule in sorted(spec.policy.approvals.items())
    )
    unverified = (
        ()
        if profile.verified
        else (
            f"the {spec.profile.value} profile is unverified: spec 03 has not met its requirements "
            f"({', '.join(profile.requires)})",
        )
    )
    return CompositionSummary(
        profile=spec.profile,
        capabilities=tuple(sorted(spec.capabilities)),
        tools=tools,
        approvals=approvals,
        limits=profile.run_limits(spec),
        spend=spec.budget,
        unverified=unverified,
        skill_pins=skill_pins,
    )


def _sandbox_finding(spec: AgentSpec, refused: list[Refusal]) -> None:
    """S4-1 / the rules every door applies to the code sandbox (hosts/sandbox_service.py) are findings here, so
    `agentogami check` says what Go live, the export, the package and the appliance build would refuse."""
    from agentogami.hosts.sandbox_service import refusal
    problem = refusal({"capabilities": dict(spec.capabilities), "profile": spec.profile.value}, spec.audience,
                      door="", delivered=False)
    if problem is not None:
        refused.append(Refusal(rule="code-sandbox", where="capabilities", message=problem,
                               hint="the private code sandbox is code_sandbox on an internal agent, run as the operator profile; "
                                    "exec and tasks are the brain's own"))


def _delivery_finding(root: Path, env: str, spec: AgentSpec, deploy: DeploySpec, refused: list[Refusal]) -> None:
    """05.53 / the delivery file (`deploy/<env>.delivery.yaml`) is checked with the other two files. A file that does
    not load, or one that attaches the public widget to an internal agent or to a deployment that does not declare
    `public_widget`, is a finding here, not only a refusal when the host starts."""
    from agentogami.hosts.client import ClientFiles
    from agentogami.hosts.delivery import DeliveryRefused, load_delivery
    try:
        load_delivery(ClientFiles(root=root, env=env, spec=spec, deploy=deploy))
    except DeliveryRefused as problem:
        refused.append(Refusal(rule="delivery", where=f"deploy/{env}.delivery.yaml", message=str(problem),
                               hint="the public chat widget is a customer channel: use a customer-audience agent "
                                    "that declares public_widget in channels, and fix the key the message names"))


def _woocommerce_finding(root: Path, env: str, spec: AgentSpec, deploy: DeploySpec, refused: list[Refusal]) -> None:
    """D5: the WooCommerce file (`deploy/<env>.woocommerce.yaml`) is checked with the other files: one that does not load is
    a finding, and so is a spec that selects `woocommerce` where the deployment has no shop."""
    from agentogami.hosts.client import ClientFiles
    from agentogami.hosts.woocommerce_wiring import WooCommerceRefused, load_woocommerce, woocommerce_problems
    files = ClientFiles(root=root, env=env, spec=spec, deploy=deploy)
    where = f"deploy/{env}.woocommerce.yaml"
    try:
        config = load_woocommerce(files)
    except WooCommerceRefused as problem:
        refused.append(Refusal(rule="woocommerce", where=where, message=str(problem),
                               hint="the file names the shop's https address, the account and user that own its credentials and "
                                    "the references (names, never values) of its REST key pair"))
        return
    for problem in woocommerce_problems(spec, config, env):
        refused.append(Refusal(rule="woocommerce", where=where, message=problem,
                               hint="add the file: shop, account, user, key and secret (see agentogami/hosts/woocommerce_wiring.py)"))


def _plans_finding(root: Path, env: str, deploy: DeploySpec, refused: list[Refusal]) -> None:
    """The plans file (`deploy/<env>.plans.yaml`) is checked with the other files: one that does not load, or whose
    paid cap has no default cap to sit beside, is a finding (a host start would refuse it)."""
    from agentogami.hosts.plans import PlansRefused, load_plans, with_plans
    from agentogami.kernel.budget import PeriodAllowances
    where = f"deploy/{env}.plans.yaml"
    try:
        with_plans(PeriodAllowances(principal_day=deploy.budget.principal_day), load_plans(SimpleNamespace(root=root, env=env)), env)
    except PlansRefused as problem:
        refused.append(Refusal(rule="plans", where=where, message=str(problem),
                               hint="the file is paid: day: {currency, amount} and accounts: [...], in the currency of the "
                                    "deploy file's budget.principal_day, which is the trial plan's cap (agentogami/hosts/plans.py)"))


def _deploy_files_finding(root: Path, env: str, spec: AgentSpec, deploy: DeploySpec, refused: list[Refusal]) -> None:
    """The route file (`deploy/<env>.route.yaml`) and the thinking file (`deploy/<env>.thinking.yaml`) are
    read with the host's own loaders; a refusal is the finding the host's start line names, in the same sentence."""
    from agentogami.hosts.client import DeployFileRefused
    from agentogami.hosts.route_models import load_route_models
    from agentogami.hosts.thinking_levels import load_thinking_levels
    for load in (load_route_models, load_thinking_levels):
        try:
            load(root, env, deploy, spec)
        except DeployFileRefused as problem:
            refused.append(Refusal(rule=problem.rule, where=problem.where, message=problem.message,
                                   hint="fix the place it names in the file beside the deploy file; the host refuses to start until then"))


def _environment_mismatch(env: str, declared: str) -> Refusal:
    """The refusal for `deploy/<env>.yaml` that says `environment: <declared>`: validate reads the file's own
    `environment`, so the rules of `env` (prod's finite limits and prices, say) would never be applied to it."""
    return Refusal(
        rule="environment",
        where=f"deploy/{env}.yaml",
        message=f"the file says environment: {declared}, but --env {env} names it, so {env}'s rules are not applied to it",
        hint=f"set environment: {env} in deploy/{env}.yaml, so the file name and the environment agree",
    )


def _loaded(load: Callable[[Path], _T], path: Path, where: str, refused: list[Refusal]) -> _T | None:
    """`load(path)`, or ``None`` with the loader's refusals added to `refused`, one `load` refusal for each of
    its lines, at `where` (the file as the operator names it). A line starts with the file's name; `where` says
    it already."""
    try:
        return load(path)
    except SpecRejected as rejected:
        for line in _refusal_lines(rejected):
            refused.append(Refusal(rule="load", where=where, message=line.removeprefix(f"{path.name}: ")))
        return None


def render_text(report: CheckReport) -> str:
    """One line for each finding (a refusal, a warning, a scan problem, an unresolvable reference), then the
    composition report if there is one, then a summary line. A reference that resolved is not a finding."""
    lines = []
    validation = report.validation
    refusals = report.file_refusals + (() if validation is None else validation.refusals)
    for refusal in refusals:
        lines.append(_line(f"refused [{refusal.rule}] {refusal.where}: {refusal.message}", refusal.hint))
    for warning in () if validation is None else validation.warnings:
        lines.append(_line(f"warning [{warning.rule}] {warning.where}: {warning.message}", warning.hint))
    for problem in report.client.problems:
        lines.append(_line(f"client {problem.module}:{problem.line}: {problem.why}"))
    unresolved = [secret for secret in report.secrets if secret.status != "resolved"]
    for secret in unresolved:
        kind = "" if secret.kind is None else secret.kind.value
        action = "" if secret.variable is None else f"; set {secret.variable}"
        lines.append(_line(f"unresolvable {secret.where}: {secret.name} ({kind}{action})"))
    if report.composition is not None:
        lines.extend(_composition_lines(report.composition))
    for server_id, review in sorted(report.mcp_pins.items()):
        lines.append(f"MCP pins {server_id}: {review['status']}")
        if review["status"] == "unverified":
            lines.append(_line(review["diagnostic"]))
        else:
            for kind, names in sorted(review["changes"].items()):
                lines.append(f"  {kind}: {json.dumps(names)}")
            lines.append("  final model definitions:")
            lines.append(json.dumps(review["definitions"], sort_keys=True, indent=2))
            lines.append("  proposed allowlist patch (review only):")
            lines.append(json.dumps(review["proposed_allowlist_patch"], sort_keys=True, indent=2))
    for index, review in sorted(report.skill_pins.items()):
        lines.append(f"Skill pin {index}: {review['status']}")
        if review["status"] == "unverified":
            lines.append(_line(review["diagnostic"]))
        else:
            lines.append("  proposed hash (review only): " + review["proposed_hash"])
    summary = ", ".join(
        [
            _count(len(refusals), "refusal"),
            _count(len(report.client.problems), "client problem"),
            _count(len(unresolved), "unresolvable reference"),
        ]
        + ([_count(len(validation.warnings), "warning")] if validation is not None and validation.warnings else [])
    )
    lines.append(f"check {'ok' if report.ok else 'failed'} ({report.environment}): {summary}")
    return "\n".join(lines)


def _composition_lines(composition: CompositionSummary) -> list[str]:
    """The composition report as text: a heading, then one indented line for each tool and each other part."""
    # Pattern from hermes-agent@0a374d167 hermes_cli/plugin_dev.py:DoctorReport.format_text (L191-204): the
    # facts about what was loaded (manifest, registrations) are printed beside the findings, from the same record.
    lines = [f"composition: profile {composition.profile.value}"]
    lines.append(f"  capabilities: {', '.join(composition.capabilities) or 'none'}")
    for pin in composition.skill_pins:
        lines.append(f"  skill {pin.get('path', pin.get('ref'))}: {pin['hash']}")
    for tool in composition.tools:
        key = tool.resource_key or ("resource key declared" if tool.declares_resource_key else "no resource key")
        lines.append(f"  tool {tool.name} v{tool.version}: {tool.effect.value}, approval {tool.approval}, {key}")
    if not composition.tools:
        lines.append("  tools: none")
    for approval in composition.approvals:
        who = f"role {approval.role}" + (", not the requester" if approval.not_requester else "")
        expiry = "" if approval.expires_after is None else f", expires after {approval.expires_after}"
        lines.append(f"  approval {approval.action}: {who}{expiry}")
    if not composition.approvals:
        lines.append("  approvals: none")
    limits = composition.limits
    lines.append(
        f"  limits: model_requests {limits.model_requests}, tool_calls {limits.tool_calls}, "
        f"active_time_s {limits.active_time_s}, deadline_s {limits.deadline_s}, "
        f"max_policy_denials {limits.max_policy_denials}, max_depth {limits.max_depth}"
    )
    spend = composition.spend
    amounts = [
        f"{name} {_money(amount)} {spend.currency}" if amount is not None else f"no {name}"
        for name, amount in (("per_run", spend.per_run), ("per_deployment_day", spend.per_deployment_day))
    ]
    lines.append(f"  spend: {spend.mode.value}, {', '.join(amounts)}")
    lines.append(f"  unverified: {'; '.join(composition.unverified) or 'none'}")
    return lines


def _money(amount: Decimal) -> str:
    """An amount for a person: the spec's six decimal places with trailing zeros dropped, but two kept
    (``0.500000`` is ``0.50``, ``10.000000`` is ``10.00``, ``0.123456`` stays)."""
    whole, _, fraction = f"{amount:f}".partition(".")
    return f"{whole}.{fraction.rstrip('0').ljust(2, '0')}"


def _line(text: str, hint: str | None = None) -> str:
    """One line: the finding's text on a single line, with its hint in parentheses when it has one."""
    text = " ".join(text.split())
    return f"{text} ({' '.join(hint.split())})" if hint else text


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _refusal_lines(rejected: SpecRejected) -> list[str]:
    """The refusals of a `SpecRejected` from compose's loaders (`{"refusals": [...]}`), one line each. They
    name a line or a field and never quote the file's text."""
    report = rejected.report
    refusals = report.get("refusals") if isinstance(report, Mapping) else None
    lines = [" ".join(str(refusal).split()) for refusal in refusals or ()]
    return lines or ["the spec or the deploy file was refused"]


def _references(value: object, where: str = "") -> Iterator[tuple[str, SecretRef]]:
    """Every `SecretRef` in the deploy file, with its place (``providers.anthropic.api_key``), in the file
    schema's field order, the mappings' sorted key order and the sequences' order. Walking the record, not a list
    of fields, means a reference in a section a later stage adds is checked too. A token of `identity.tokens` is
    named by its account and user (``identity.tokens[t1/u1].token``), another sequence's item by its index."""
    if isinstance(value, SecretRef):
        yield where, value
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            yield from _references(getattr(value, name), f"{where}.{name}" if where else name)
    elif isinstance(value, Mapping):
        for key in sorted(value):
            yield from _references(value[key], f"{where}.{key}" if where else str(key))
    elif isinstance(value, tuple):
        for index, item in enumerate(value):
            place = f"{where}[{item.account}/{item.user}]" if isinstance(item, TokenSpec) else f"{where}.{index}"
            yield from _references(item, place)


async def _resolve_all(secrets: SecretResolver, references: list[tuple[str, SecretRef]]) -> tuple[SecretCheck, ...]:
    """Resolve each reference, keeping its status and nothing else. The `Secret` is dropped as soon as the
    call returns."""
    from_environment = isinstance(secrets, EnvSecretResolver)
    checks = []
    for where, ref in references:
        variable = variable_for(ref) if from_environment else None
        kind: SecretErrorKind | None
        try:
            await secrets.resolve(ref)
            kind = None
        except SecretUnavailable as unavailable:
            kind = unavailable.kind
        except Exception:  # a resolver's own bug; its text may carry the value, so only the kind is kept
            kind = SecretErrorKind.INTERNAL
        status: Literal["resolved", "unresolvable"] = "resolved" if kind is None else "unresolvable"
        checks.append(SecretCheck(where=where, name=ref.secret, status=status, kind=kind, variable=variable))
    return tuple(checks)


@contextmanager
def _client_importable(root: Path, modules: Iterable[str]) -> Iterator[None]:
    """`root`, and `root/src` when the client has one, first on `sys.path` while compose imports the spec's
    `tools.modules`, then put back: `sys.path` as it was, the modules the import loaded from `root` removed, and
    any module of the same top-level name that was already loaded restored. A fresh check process has none to
    restore; an in-process one (a test, a second check) must not see a stale `tools` from another folder.

    The installed product's own package (`agentogami`) is never swept: a module of it that a client lists (the
    brain's `brain.kernel`, 02.02 part c) comes from the install, not from `root`, and importing
    `agentogami` afresh would make a second copy of every class, so compose's isinstance tests against the first
    copy (a legacy `FunctionTool`, a `ToolBinding`) would not know the module's tools."""
    tops = {name.split(".")[0] for name in modules} - {__name__.split(".")[0]}
    held = {name: module for name, module in sys.modules.items() if name.split(".")[0] in tops}
    for name in held:
        del sys.modules[name]
    resolved = root.resolve()
    added = [str(root), str(root / "src")] if (root / "src").is_dir() else [str(root)]
    sys.path[0:0] = added
    importlib.invalidate_caches()
    try:
        yield
    finally:
        for entry in added:
            with suppress(ValueError):
                sys.path.remove(entry)
        for name in [name for name, module in sys.modules.items() if _loaded_from(module, resolved)]:
            del sys.modules[name]
        sys.modules.update(held)


def _loaded_from(module: ModuleType, folder: Path) -> bool:
    origin = getattr(module, "__file__", None)
    if not origin:
        return False
    try:
        return Path(origin).resolve().is_relative_to(folder)
    except (OSError, ValueError):
        return False
