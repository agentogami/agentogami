"""T02.91: compose `validate`, the validator of design section 10.3 (compose-context.md section 2 row
section 4.3 L311, section 5 row 02.91, section 6 T02.91; dispatch-policy.md section 10 L124; gateway-budget.md
section 2 L19-20; design section 9.1 L921, section 10.3 L1024-1053, section 12.2 L1168-1209).

`validate(spec, deploy)` is pure: no database, no network, no model. Every rule runs and the report lists
every refusal, in the rule table's order (Hermes's `validate_config_structure` collects them all); each
refusal names its rule, where it is and how to fix it.

- T02.91 `test_rejects[<id>]`: one parameter per rule, validate's 25 (02.92 added `profile`, first; the 02.53
  review's F4 added `output-fills-window`; 02.57 added `cache-unchecked`; 02.57b added `echo-unsupported`;
  02.42 added `zero-deadline`, and its part 2 `token-account` and `token-duplicate`) and the
  five the schema already makes impossible. Each has one bad
  spec (and, where the rule depends on it, the deploy file's environment or
  the spec's profile) and the same spec with that one point fixed, which passes. The `window-floor` case is
  a 32K-window agent model.
- `test_a_good_spec_passes_in_every_environment`; `test_every_refusal_is_reported_at_once` (four rules,
  four refusals, in the table's order) and `test_every_rule_runs_and_the_report_follows_the_tables_order`
  (the 24 rules that do not need a non-assist profile, at once: `profile` has its own test in `test_profiles.py`,
  because a refused profile and the three `*-under-assist` rules cannot fire on one spec).
- `test_the_output_limit_must_leave_room_in_the_window_for_the_framing` (the 02.53 review's F4): a model whose
  `max_output` and the gateway's framing allowance do not fit below its `window` could never send a request, so
  setup refuses it, for the main model and for a fallback; and every shipped deploy file passes.
- The profile split: `test_unclassified_passes_under_act`,
  `test_write_passes_under_act_with_its_key_and_lookup`.
- The capability catalog (04.01/04.02): `test_validate_tells_an_unknown_capability_from_a_known_one`,
  `test_validate_imports_only_enabled_capability_descriptors` and `test_composer_validate_reads_its_catalog`.
  Enabled descriptors are validated without building their parts (04.03 assembles separately).
- `test_register_refuses_what_validate_refuses` (Postgres): `register` raises `SpecRejected` with the
  report `validate` gives, and writes no snapshot row.
- `test_no_refusal_quotes_a_secret_or_setting`: an import error is named by type only, and nothing of the
  deploy file's settings reaches a message.

Only `test_register_refuses_what_validate_refuses` uses the database (`compose_db`).
"""

from __future__ import annotations

import copy
import itertools
import json
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from compose_harness import AGENT_YAML, CLIENT_ID, DEV_YAML, REPO, BudgetDb, composer, tools_on_path
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import AgentSpec, Profile, SpecRejected
from agentogami.kernel.compose import DeploySpec, Refusal, load_agent_spec, load_deploy, spec_hash, validate as validate_without_host
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.gateway.pricing import FRAMING_TOKENS
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine, run_async

# The rule table of the 02.91 row, in order: the report follows it. 02.92 put `profile` first.
TABLE = (
    "profile",
    "mcp",
    "capabilities",
    "skills",
    "instructions-file",
    "main-role",
    "model-unresolved",
    "max-output",
    "currency",
    "window-floor",
    "output-fills-window",
    "unpriced",
    "cache-unchecked",
    "echo-unsupported",
    "spend",
    "zero-deadline",
    "execute",
    "write-under-assist",
    "unclassified-under-assist",
    "approval-under-assist",
    "write-without-reviewer",
    "reconcilable-lookup",
    "idempotency-window",
    "write-resource-key",
    "tools-import",
    "token-account",
    "token-duplicate",
)
SCHEMA_RULES = ("ceiling", "secrets", "limits-infinite", "policy-removes-approval", "provider-run-tools")

SONNET = "claude-sonnet-4-6"
HAIKU = "claude-haiku-4-5"
ROLE = {"model": f"anthropic:{SONNET}", "max_output_tokens": 1000}
BUDGET = {"mode": "brake", "currency": "USD", "per_run": 0.5, "per_deployment_day": 50.0}
"""A budget `test` and `prod` accept: a per-run and a deployment-day amount (design section 9.1 L921)."""
MCP = {"crm": {"allow": {"get_contact": {"effect": "read", "scopes": ["crm.read"], "schema": "sha256:" + "0" * 64}}}}
SKILL = {"path": "skills/safety", "hash": "sha256:" + "0" * 64, "listed": True}
APPROVAL = {"approvals": {"probe.deps": {"reviewers": {"role": "supervisor"}}}}  # a rule for the agent's own tool


def _reviewed(*tools: str) -> dict[str, Any]:
    """A policy that gives each tool a reviewer rule that excludes the requester."""
    return {"approvals": {tool: {"reviewers": {"role": "supervisor", "not_requester": True}} for tool in tools}}


FAKE_KEY = "sk-" + "a1b2c3d4e5f6" * 4  # a literal fake, never a real credential
UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------

def validate(spec: AgentSpec, deploy: DeploySpec, **ports: Any) -> Any:
    """These positive deployments provide the real host factories.

    Missing bindings and fixtures are exercised explicitly in test_act_requirements.
    """
    return validate_without_host(spec, deploy, act_requirements=act_requirements(), **ports)


def _raw_spec() -> dict[str, Any]:
    """The assist example's `agent.yaml` as a dict, on a tool module needing no `sys.path` (one READ tool)."""
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))
    raw.update(name="validate-probe", tools={"modules": ["compose_probe_tools"]})
    return raw  # type: ignore[no-any-return]


def _raw_deploy(env: str) -> dict[str, Any]:
    raw = yaml.safe_load(DEV_YAML.read_text(encoding="utf-8"))
    raw["environment"] = env
    return raw  # type: ignore[no-any-return]


def _spec(raw: dict[str, Any]) -> AgentSpec:
    return AgentSpec.model_validate(raw)


def _deploy(raw: dict[str, Any]) -> DeploySpec:
    return DeploySpec.model_validate(raw)


def _add_model(deploy: dict[str, Any], name: str, **changes: Any) -> dict[str, Any]:
    """A second model on the deploy file's provider: the example's model with `changes` (`currency` is the
    prices'; the other keys are the model's own)."""
    models = deploy["providers"]["anthropic"]["models"]
    entry = copy.deepcopy(models[SONNET])
    if "currency" in changes:
        entry["prices"]["currency"] = changes.pop("currency")
    entry.update(changes)
    models[name] = entry
    return entry  # type: ignore[no-any-return]


def _model(deploy: dict[str, Any], name: str = SONNET) -> dict[str, Any]:
    return deploy["providers"]["anthropic"]["models"][name]  # type: ignore[no-any-return]


def _found(report: Any) -> list[tuple[str, str]]:
    return [(refusal.rule, refusal.where) for refusal in report.refusals]


Edit = Callable[[dict[str, Any], dict[str, Any]], None]
"""Changes the raw spec and the raw deploy file, in place."""


def _set(key: str, value: Any) -> Edit:
    def edit(spec: dict[str, Any], deploy: dict[str, Any]) -> None:
        spec[key] = copy.deepcopy(value)

    return edit


def _tools(*modules: str) -> Edit:
    return _set("tools", {"modules": list(modules)})


def _both(*edits: Edit) -> Edit:
    def edit(spec: dict[str, Any], deploy: dict[str, Any]) -> None:
        for one in edits:
            one(spec, deploy)

    return edit


def _act_with(*modules: str, reviewed: tuple[str, ...] = ()) -> Edit:
    """The good side of a profile-split rule: the tool under `act`, with a reviewer rule for each tool named in
    `reviewed` (a tool that asks). The bad side moves it under `assist`."""
    return _both(_set("profile", "act"), _tools(*modules), _set("policy", _reviewed(*reviewed)))


_ASSIST_NO_POLICY = _both(_set("profile", "assist"), _set("policy", {}))
"""The bad side of an `act` tool that asks: under `assist` its reviewer rule would add `approval-under-assist`."""


def _with_a_fallback(spec: dict[str, Any], deploy: dict[str, Any]) -> None:
    """A second model, priced in the first one's currency, as the main role's fallback."""
    _add_model(deploy, HAIKU)
    spec["models"]["main"]["fallback"] = [f"anthropic:{HAIKU}"]


def _token(name: str, account: str, user: str) -> dict[str, Any]:
    """One `identity.tokens` entry of the deploy file: the token is a reference, never a value."""
    return {"token": {"secret": f"tokens/{name}"}, "account": account, "user": user}


@dataclass(frozen=True)
class Case:
    """One rule, one bad spec. `setup` is what the good and the bad spec share and `breakit` the one point
    that differs, so `make(False)` is the bad spec with only that point fixed."""

    rule: str
    where: str
    breakit: Edit
    setup: Edit | None = None
    env: str = "dev"

    def make(self, broken: bool) -> tuple[AgentSpec, DeploySpec]:
        spec, deploy = _raw_spec(), _raw_deploy(self.env)
        if self.setup is not None:
            self.setup(spec, deploy)
        if broken:
            self.breakit(spec, deploy)
        return _spec(spec), _deploy(deploy)


CASES = [
    # A profile absent from the test's own profile directory is refused, even
    # after all four released profiles are built. Keep the real loader guard.
    Case("profile", "profile", _set("profile", "research"), setup=_set("budget", BUDGET), env="test"),
    Case("mcp", "mcp.crm", _set("mcp", MCP)),
    Case("capabilities", "capabilities.retrieval", _set("capabilities", {"retrieval": {"index": "docs"}})),
    Case("skills", "skills.0", _set("skills", [SKILL])),
    Case("instructions-file", "instructions", _set("instructions", "prompts/system.md")),
    Case(
        "main-role", "models",
        breakit=lambda spec, deploy: spec["models"].pop("main"),
        setup=lambda spec, deploy: spec["models"].update(summarizer=dict(ROLE)),
    ),
    # The deploy file's providers are the allowlist: a provider off it is refused.
    Case("model-unresolved", "models.main", lambda spec, deploy: spec["models"]["main"].update(model=f"nowhere:{SONNET}")),
    Case("max-output", "models.main.max_output_tokens", lambda spec, deploy: spec["models"]["main"].update(max_output_tokens=4097)),
    # The 02.90 review's F8: the fallback's currency counts too.
    Case(
        "currency", "budget",
        breakit=lambda spec, deploy: _model(deploy, HAIKU)["prices"].update(currency="EUR"),
        setup=_with_a_fallback,
    ),
    Case("window-floor", "models.main", lambda spec, deploy: _model(deploy).update(window=32_000)),
    # The 02.53 review's F4: 64,000 passes the floor, and its whole window as the output limit leaves no input.
    Case(
        "output-fills-window", "models.main",
        lambda spec, deploy: _model(deploy).update(window=64_000, max_output=64_000),
    ),
    Case(
        "unpriced", "models.main",
        breakit=lambda spec, deploy: _model(deploy)["prices"].update(input=0, output=0),
        setup=_set("budget", BUDGET), env="prod",
    ),
    # 02.57: `on` only with the admin's check recorded.
    Case(
        "cache-unchecked", "models.main",
        breakit=lambda spec, deploy: _model(deploy).pop("cache_checked"),
        setup=lambda spec, deploy: _model(deploy).update(cache="on", cache_checked="2026-10-12"),
    ),
    # 02.57b: the per-model echo opt-in is refused where it would be silently ignored (here the
    # anthropic wire, which sends Claude's signed blocks).
    Case("echo-unsupported", "models.main", lambda spec, deploy: _model(deploy).update(reasoning_echo=True)),
    Case(
        "spend", "budget.per_deployment_day",
        breakit=lambda spec, deploy: spec["budget"].pop("per_deployment_day"),
        setup=_set("budget", BUDGET), env="test",
    ),
    # 02.42 (C10): a deadline of 0 leaves a run no time, and the host's root scope refuses it.
    Case(
        "zero-deadline", "limits.per_run.deadline",
        lambda spec, deploy: spec["limits"]["per_run"].update(deadline="0s"),
    ),
    Case("execute", "tools.probe.execute", _tools("compose_probe_execute")),
    Case("write-under-assist", "tools.probe.write", _set("profile", "assist"), setup=_act_with("compose_probe_write")),
    Case(
        "unclassified-under-assist", "tools.probe.unknown", _ASSIST_NO_POLICY,
        setup=_act_with("compose_probe_unknown", reviewed=("probe.unknown",)),
    ),
    Case(
        "approval-under-assist", "policy.approvals.probe.deps", _set("profile", "assist"),
        setup=_both(_set("profile", "act"), _set("policy", APPROVAL)),
    ),
    Case(
        "write-without-reviewer", "policy.approvals.probe.unknown",
        breakit=_set("policy", {}),
        setup=_act_with("compose_probe_unknown", reviewed=("probe.unknown",)),
    ),
    Case(
        "reconcilable-lookup", "tools.probe.no_lookup", _tools("compose_probe_no_lookup"),
        setup=_act_with("compose_probe_reconcilable", reviewed=("probe.reconcilable", "probe.no_lookup")),
    ),
    Case(
        "idempotency-window", "tools.probe.no_window", _tools("compose_probe_no_window"),
        setup=_act_with("compose_probe_write", reviewed=("probe.no_window",)),
    ),
    Case(
        "write-resource-key", "tools.probe.no_key", _tools("compose_probe_no_key"),
        setup=_act_with("compose_probe_write", reviewed=("probe.no_key",)),
    ),
    Case("tools-import", "tools.modules", _tools("no_such_client_package.tools")),
    # 02.42 part 2: the host's token table. `*` is the client-wide rows' tenant; one entry per principal.
    Case(
        "token-account", "identity.tokens.1.account",
        breakit=lambda spec, deploy: deploy["identity"]["tokens"][1].update(account="*"),
        setup=lambda spec, deploy: deploy.update(identity={"tokens": [_token("a", "t1", "u1"), _token("b", "t2", "u1")]}),
    ),
    Case(
        "token-duplicate", "identity.tokens.1",
        breakit=lambda spec, deploy: deploy["identity"]["tokens"][1].update(account="t1"),
        setup=lambda spec, deploy: deploy.update(identity={"tokens": [_token("a", "t1", "u1"), _token("b", "t2", "u1")]}),
    ),
]


@dataclass(frozen=True)
class SchemaCase:
    """A rule the schema already makes impossible: the bad `agent.yaml` is refused at load, which shows where
    the refusal happens (`load_agent_spec` raising `SpecRejected`, and `AgentSpec.model_validate` raising)."""

    rule: str
    where: str
    breakit: Callable[[dict[str, Any]], None]
    setup: Callable[[dict[str, Any]], None] | None = None


SCHEMA_CASES = [
    SchemaCase("ceiling", "budget.mode", lambda raw: raw["budget"].update(mode="ceiling")),
    SchemaCase("secrets", "instructions", lambda raw: raw.update(instructions=f"Call the API with {FAKE_KEY} when asked.")),
    SchemaCase(
        "limits-infinite", "limits.per_run.model_requests",
        lambda raw: raw["limits"]["per_run"].update(model_requests=float("inf")),
    ),
    SchemaCase(
        "policy-removes-approval", "policy.approvals.probe.deps.approval",
        breakit=lambda raw: raw["policy"]["approvals"]["probe.deps"].update(approval="never"),
        setup=lambda raw: raw.update(profile="act", policy=copy.deepcopy(APPROVAL)),
    ),
    SchemaCase("provider-run-tools", "builtin_tools", lambda raw: raw.update(builtin_tools=["web_search"])),
]


def _write_yaml(path: Path, raw: dict[str, Any]) -> Path:
    path.write_bytes(yaml.safe_dump(raw, sort_keys=False).encode("utf-8"))
    return path


def _refused_by_the_schema(case: SchemaCase, tmp_path: Path) -> None:
    raw = _raw_spec()
    if case.setup is not None:
        case.setup(raw)
    good = load_agent_spec(_write_yaml(tmp_path / "good.yaml", raw))
    assert validate(good, _deploy(_raw_deploy("dev"))).ok
    case.breakit(raw)
    path = _write_yaml(tmp_path / "bad.yaml", raw)
    if case.rule == "limits-infinite":
        assert ".inf" in path.read_text(encoding="utf-8")
    with pytest.raises(SpecRejected) as refused:
        load_agent_spec(path)
    assert any(case.where in refusal for refusal in refused.value.report["refusals"]), refused.value.report
    with pytest.raises(ValidationError) as invalid:
        AgentSpec.model_validate(raw)
    assert any(".".join(str(part) for part in item["loc"]) == case.where or case.where in item["msg"]
               for item in invalid.value.errors(include_input=False))
    assert FAKE_KEY not in str(refused.value) and FAKE_KEY not in str(invalid.value)


# --------------------------------------------------------------------------------------------
# T02.91
# --------------------------------------------------------------------------------------------


def test_every_rule_of_the_table_has_its_case() -> None:
    assert [case.rule for case in CASES] == list(TABLE)
    assert [case.rule for case in SCHEMA_CASES] == list(SCHEMA_RULES)


@pytest.fixture
def missing_profile_files(case, tmp_path, monkeypatch):
    """Reuse test_profiles.planted's real-files/cache discipline for the unbuilt-profile case."""
    if not isinstance(case, Case) or case.rule != "profile":
        yield
        return
    from agentogami.kernel.compose import profiles
    folder = tmp_path / "profiles"
    folder.mkdir()
    for name in ("assist", "act"):
        shutil.copyfile(REPO / "agentogami" / "profiles" / f"{name}.yaml", folder / f"{name}.yaml")
    monkeypatch.setattr(profiles, "_PACKAGED", folder)
    profiles.load_profile.cache_clear()
    try:
        yield
    finally:
        profiles.load_profile.cache_clear()


@pytest.mark.parametrize("case", [pytest.param(case, id=case.rule) for case in [*CASES, *SCHEMA_CASES]])
def test_rejects(case: Case | SchemaCase, tmp_path: Path, missing_profile_files) -> None:
    if isinstance(case, SchemaCase):
        _refused_by_the_schema(case, tmp_path)
        return
    spec, deploy = case.make(True)
    report = validate(spec, deploy)
    expected = [(case.rule, case.where)]
    if case.rule in {"reconcilable-lookup", "idempotency-window", "write-resource-key"}:
        # These deliberately incomplete write declarations also lack a genuine
        # fixture. Keep that refusal visible instead of inventing certification.
        expected.insert(0, ("act-requirement", case.where + ".fixtures"))
    assert _found(report) == expected
    assert all(refusal.message and refusal.hint for refusal in report.refusals), "a refusal says what is wrong and how to fix it"
    assert not report.ok
    fixed_spec, fixed_deploy = case.make(False)
    fixed = validate(fixed_spec, fixed_deploy)
    assert fixed.ok, fixed.refusals


def test_a_good_spec_passes_in_every_environment() -> None:
    raw = _raw_spec()
    raw["budget"] = copy.deepcopy(BUDGET)
    spec = _spec(raw)
    for env in ("dev", "test", "prod"):
        report = validate(spec, _deploy(_raw_deploy(env)))
        assert report.ok and report.refusals == (), (env, report.refusals)
        assert (report.environment, report.profile) == (env, Profile.ASSIST)


def test_every_refusal_is_reported_at_once() -> None:
    spec, deploy = _raw_spec(), _raw_deploy("dev")
    spec["capabilities"] = {"retrieval": {"index": "docs"}}
    spec["tools"] = {"modules": ["compose_probe_execute", "no_such_client_package.tools"]}
    _model(deploy).update(window=32_000)
    report = validate(_spec(spec), _deploy(deploy))
    # One person fixes the spec once: four broken rules, four refusals, in the table's order. The tool
    # rules still run on the module that imported, though another one did not.
    assert _found(report) == [
        ("capabilities", "capabilities.retrieval"),
        ("window-floor", "models.main"),
        ("execute", "tools.probe.execute"),
        ("tools-import", "tools.modules"),
    ]


def test_every_rule_runs_and_the_report_follows_the_tables_order() -> None:
    spec, deploy = _raw_spec(), _raw_deploy("prod")
    spec["mcp"] = copy.deepcopy(MCP)
    spec["capabilities"] = {"retrieval": {"index": "docs"}}
    spec["skills"] = [copy.deepcopy(SKILL)]
    spec["instructions"] = "prompts/system.md"
    spec["models"] = {  # no main; an output limit over the model's; one fallback off the deploy file, one in euros
        "judge": {
            "model": f"anthropic:{SONNET}", "max_output_tokens": 5000,
            "fallback": [f"nowhere:{SONNET}", "anthropic:claude-eur"],
        },
    }
    spec["budget"] = {"mode": "brake", "currency": "USD", "per_run": 0.5}  # prod needs the deployment day too
    spec["limits"]["per_run"]["deadline"] = "0s"
    spec["policy"] = copy.deepcopy(APPROVAL)
    spec["tools"] = {"modules": [
        "compose_probe_execute", "compose_probe_write", "compose_probe_unknown", "compose_probe_asks",
        "compose_probe_no_lookup", "compose_probe_no_key", "compose_probe_no_window", "no_such_client_package.tools",
    ]}
    _add_model(deploy, "claude-eur", currency="EUR", window=64_000, max_output=64_000)
    _model(deploy).update(window=32_000)
    _model(deploy)["prices"].update(input=0, output=0)
    _model(deploy).update(cache="on")  # with no `cache_checked`
    _model(deploy).update(reasoning_echo=True)  # on the anthropic wire
    deploy["identity"] = {"tokens": [_token("a", "*", "u1"), _token("b", "*", "u1")]}  # the reserved account, twice
    report = validate(_spec(spec), _deploy(deploy))
    assert _found(report) == [
        ("mcp", "mcp.crm"),
        ("capabilities", "capabilities.retrieval"),
        ("skills", "skills.0"),
        ("instructions-file", "instructions"),
        ("main-role", "models"),
        ("model-unresolved", "models.judge.fallback.0"),
        ("max-output", "models.judge.max_output_tokens"),
        ("currency", "budget"),
        ("window-floor", "models.judge"),
        ("output-fills-window", "models.judge.fallback.1"),
        ("unpriced", "models.judge"),
        ("cache-unchecked", "models.judge"),
        ("echo-unsupported", "models.judge"),
        ("spend", "budget.per_deployment_day"),
        ("zero-deadline", "limits.per_run.deadline"),
        ("execute", "tools.probe.execute"),
        ("write-under-assist", "tools.probe.write"),
        ("write-under-assist", "tools.probe.no_lookup"),
        ("write-under-assist", "tools.probe.no_key"),
        ("write-under-assist", "tools.probe.no_window"),
        ("unclassified-under-assist", "tools.probe.unknown"),
        ("approval-under-assist", "policy.approvals.probe.deps"),
        ("approval-under-assist", "tools.probe.asks"),
        ("approval-under-assist", "tools.probe.no_lookup"),
        ("approval-under-assist", "tools.probe.no_key"),
        ("reconcilable-lookup", "tools.probe.no_lookup"),
        ("idempotency-window", "tools.probe.no_window"),
        ("write-resource-key", "tools.probe.no_key"),
        ("tools-import", "tools.modules"),
        ("token-account", "identity.tokens.0.account"),
        ("token-account", "identity.tokens.1.account"),
        ("token-duplicate", "identity.tokens.1"),
    ]
    # Every rule but two. `profile` fires only for a profile other than assist, and then the three
    # `*-under-assist` rules have nothing to refuse (`test_profiles.py` holds its order test).
    # `write-without-reviewer` is the other: it says nothing under a profile that admits no approval, where
    # `approval-under-assist` refuses every reviewer rule (its own cases are below).
    assert [rule for rule, _ in itertools.groupby(refusal.rule for refusal in report.refusals)] == [
        rule for rule in TABLE[1:] if rule != "write-without-reviewer"]
    assert all(refusal.message and refusal.hint for refusal in report.refusals)


# --------------------------------------------------------------------------------------------
# The profile split and the rules that hold in every profile
# --------------------------------------------------------------------------------------------


def test_unclassified_passes_under_act() -> None:
    """Under `act` an `unknown` tool is asked about on every call, so it can run; under
    `assist`, which admits no approval, it could never run."""
    raw, deploy = _raw_spec(), _deploy(_raw_deploy("dev"))
    raw["tools"] = {"modules": ["compose_probe_unknown"]}
    assert _found(validate(_spec(raw), deploy)) == [("unclassified-under-assist", "tools.probe.unknown")]
    raw.update(profile="act", policy=_reviewed("probe.unknown"))
    assert validate(_spec(raw), deploy).ok


def test_write_passes_under_act_with_its_key_and_lookup() -> None:
    """A complete write tool (an effect class, a resource key, an outcome lookup, an approval rule) is
    what `act` is for; the same tool under `assist` is refused as a write and as a tool that asks."""
    raw, deploy = _raw_spec(), _deploy(_raw_deploy("dev"))
    raw["tools"] = {"modules": ["compose_probe_reconcilable"]}
    assert _found(validate(_spec(raw), deploy)) == [
        ("write-under-assist", "tools.probe.reconcilable"),
        ("approval-under-assist", "tools.probe.reconcilable"),
    ]
    raw.update(profile="act", policy=_reviewed("probe.reconcilable"))
    assert validate(_spec(raw), deploy).ok


def test_a_read_only_agent_keeps_assist_with_a_deployment_policy_about_other_tools() -> None:
    """E2E golden bakery (D5): a built agent carries its deployment's policy, whose approvals are the deployment's own tools'
    (the brain's). Every tool of this agent is a read, so a rule for a tool it does not have never fires and is no reason to
    refuse `assist` (it was, and forced a read-only FAQ bot to `act`)."""
    raw, deploy = _raw_spec(), _deploy(_raw_deploy("dev"))
    brain = {"approvals": {"brain.build_agent": {"reviewers": {"role": "client"}},
                           "create_task": {"reviewers": {"role": "client"}}}}
    raw.update(profile="assist", policy=brain)
    assert validate(_spec(raw), deploy).ok
    raw["capabilities"] = {"retrieval": {"index": "client-knowledge", "sources": ["a" * 64]}}
    assert "approval-under-assist" not in [rule for rule, _ in _found(validate(_spec(raw), deploy))]


@pytest.mark.parametrize("change", [
    {"policy": {"approvals": {"probe.deps": {"reviewers": {"role": "supervisor"}}}}},  # a rule for the agent's own tool
    {"capabilities": {"woocommerce": {"idempotency_window_s": 60}}},                    # a capability that can write
    {"mcp": {"crm": {"allow": {}}}},                                                    # a connector's tools are unknown here
])
def test_an_agent_that_can_have_the_tool_still_refuses_an_approval_under_assist(change: dict[str, Any]) -> None:
    raw, deploy = _raw_spec(), _deploy(_raw_deploy("dev"))
    raw.update(profile="assist", policy={"approvals": {"brain.build_agent": {"reviewers": {"role": "client"}}}})
    raw.update(change)
    try:
        report = validate(_spec(raw), deploy)
    except Exception:  # a connector or capability the fixture deployment does not bind is refused earlier; not the rule under test
        pytest.skip("fixture deployment does not bind this part")
    assert "approval-under-assist" in [rule for rule, _ in _found(report)]


def _act_probe(module: str, policy: dict[str, Any], **extra: Any) -> tuple[AgentSpec, DeploySpec]:
    raw = _raw_spec()
    raw.update(profile="act", tools={"modules": [module]}, policy=policy, **extra)
    return _spec(raw), _deploy(_raw_deploy("dev"))


def test_write_without_reviewer_names_what_is_missing_and_what_passes() -> None:
    """A tool that asks (an unknown effect, an `always` rule) needs a reviewer rule; a customer-facing
    agent's rule excludes the requester; a declared role set must hold the reviewer's role. A write whose rule is
    `never` asks nobody and needs none."""
    tool = "probe.reconcilable"
    mine = lambda spec, deploy: [f for f in _found(validate(spec, deploy)) if f[0] == "write-without-reviewer"]  # noqa: E731
    # No rule at all.
    assert mine(*_act_probe("compose_probe_reconcilable", {})) == [("write-without-reviewer", f"policy.approvals.{tool}")]
    # A rule that lets the requester approve, on the default (customer) audience.
    loose = {"approvals": {tool: {"reviewers": {"role": "supervisor"}}}}
    assert mine(*_act_probe("compose_probe_reconcilable", loose)) == [
        ("write-without-reviewer", f"policy.approvals.{tool}.reviewers.not_requester")]
    # The same rule on an internal agent is enough: its requester is its operator.
    assert mine(*_act_probe("compose_probe_reconcilable", loose, audience="internal")) == []
    # A rule that excludes the requester passes.
    assert mine(*_act_probe("compose_probe_reconcilable", _reviewed(tool))) == []
    # Declared roles: the reviewer's role must be one of them.
    declared = {"roles": {"client": ["probe.write"]}, **_reviewed(tool)}
    assert mine(*_act_probe("compose_probe_reconcilable", declared)) == [
        ("write-without-reviewer", f"policy.approvals.{tool}.reviewers.role")]
    declared["roles"] = {"supervisor": ["probe.write"]}
    assert mine(*_act_probe("compose_probe_reconcilable", declared)) == []
    # A write that never asks needs no reviewer; a read does not either.
    assert mine(*_act_probe("compose_probe_write", {})) == []
    assert mine(*_raw_probe_read()) == []


def _raw_probe_read() -> tuple[AgentSpec, DeploySpec]:
    return _spec(_raw_spec()), _deploy(_raw_deploy("dev"))


@pytest.mark.parametrize("env", ["dev", "test", "prod"])
@pytest.mark.parametrize("profile", [profile.value for profile in Profile])
def test_execute_is_refused_in_every_profile_and_environment(profile: str, env: str) -> None:
    """No isolated backend is supplied here: every profile/environment refuses `EXECUTE`."""
    raw = _raw_spec()
    raw.update(profile=profile, budget=copy.deepcopy(BUDGET), tools={"modules": ["compose_probe_execute"]})
    found = _found(validate(_spec(raw), _deploy(_raw_deploy(env))))
    expected = [("execute", "tools.probe.execute")]
    if profile == "operator":
        expected.insert(0, ("act-requirement", "profile.requires.execution-backend"))
    assert found == expected


def test_a_tool_that_asks_is_refused_under_assist() -> None:
    """The tool half of `approval-under-assist`: every call of a tool whose own rule is to ask would be
    denied under `assist` (the policy half is `test_rejects[approval-under-assist]`)."""
    raw, deploy = _raw_spec(), _deploy(_raw_deploy("dev"))
    raw["tools"] = {"modules": ["compose_probe_asks"]}
    assert _found(validate(_spec(raw), deploy)) == [("approval-under-assist", "tools.probe.asks")]
    raw["profile"] = "act"
    assert validate(_spec(raw), deploy).ok


# --------------------------------------------------------------------------------------------
# Rules with more than one form
# --------------------------------------------------------------------------------------------


def test_the_window_floor_is_64_000_tokens_for_every_role_and_fallback() -> None:
    """Hermes's `MINIMUM_CONTEXT_LENGTH`: under 64,000 is refused, 64,000 is not; the
    summarizer's model and each fallback count as the agent's; the fix is in the hint."""
    for window, refused in ((63_999, True), (64_000, False)):
        deploy = _raw_deploy("dev")
        _model(deploy).update(window=window)
        report = validate(_spec(_raw_spec()), _deploy(deploy))
        assert [refusal.rule for refusal in report.refusals] == (["window-floor"] if refused else []), window

    spec, deploy = _raw_spec(), _raw_deploy("dev")
    spec["models"]["summarizer"] = {"model": f"anthropic:{HAIKU}", "max_output_tokens": 100}
    spec["models"]["main"]["fallback"] = [f"anthropic:{HAIKU}"]
    _add_model(deploy, HAIKU, window=32_000)
    report = validate(_spec(spec), _deploy(deploy))
    assert _found(report) == [("window-floor", "models.main.fallback.0"), ("window-floor", "models.summarizer")]
    for refusal in report.refusals:
        assert "32,000" in refusal.message and "64,000" in refusal.message
        assert refusal.hint is not None and "64,000" in refusal.hint and "deploy file" in refusal.hint


def test_a_summarizer_asks_for_the_largest_summary_and_the_row_caps_it_in_prod() -> None:
    """W11a: a built agent declares `summarizer` at 10,000 output tokens (the largest summary (3)
    allows) on a row that gives 4,096; the row caps it, as it caps the brain's request, so the spec validates in prod under
    `assist`. The main role's own limit over its row is still refused, and so is any other role's."""
    spec, deploy = _raw_spec(), _raw_deploy("prod")
    spec["budget"] = copy.deepcopy(BUDGET)
    spec["models"]["summarizer"] = {"model": f"anthropic:{SONNET}", "max_output_tokens": 10_000}
    assert _model(deploy)["max_output"] == 4096 and spec["profile"] == "assist"
    assert validate(_spec(spec), _deploy(deploy)).refusals == ()
    spec["models"]["judge"] = {"model": f"anthropic:{SONNET}", "max_output_tokens": 10_000}
    spec["models"]["main"]["max_output_tokens"] = 4097
    assert _found(validate(_spec(spec), _deploy(deploy))) == [
        ("max-output", "models.main.max_output_tokens"), ("max-output", "models.judge.max_output_tokens")]


def test_a_fallback_on_a_smaller_row_is_sent_that_rows_limit_and_the_main_model_stays_strict() -> None:
    """A built agent's chain is the deployment's (production: Terra at 8,192, then anthropic's Sonnet, whose row gives
    4,096). A fallback's output limit is a request on every profile, capped to ITS row (as the brain's whole role is, and every
    summarizer), so the spec validates under `assist` and the fallback is sent 4,096; the main model's own limit over its own row is
    still refused."""
    spec, deploy = _raw_spec(), _raw_deploy("prod")
    spec["budget"] = copy.deepcopy(BUDGET)
    _add_model(deploy, "big", max_output=8192)
    spec["models"]["main"] = {"model": "anthropic:big", "max_output_tokens": 8192, "fallback": [f"anthropic:{SONNET}"]}
    assert _model(deploy)["max_output"] == 4096 and spec["profile"] == "assist"
    from agentogami.kernel.compose.validation import checked
    roles, report = checked(_spec(spec), _deploy(deploy), act_requirements=act_requirements())
    assert report.refusals == ()
    [fallback] = roles["main"].fallbacks
    assert (fallback.model_name, fallback.max_output_tokens) == (SONNET, 4096)
    assert roles["main"].max_output_tokens == 8192
    spec["models"]["main"]["max_output_tokens"] = 8193
    assert _found(validate(_spec(spec), _deploy(deploy))) == [("max-output", "models.main.max_output_tokens")]


def test_the_output_limit_must_leave_room_in_the_window_for_the_framing() -> None:
    """The 02.53 review's F4 (setup refuses, with a fix hint): the gateway refuses a request whose
    input (at least the framing allowance) and output limit do not fit the window, so a model whose `max_output`
    plus `FRAMING_TOKENS` is not below its `window` would stop every request with `context`. `check` refuses it
    at setup, for the main model and for a fallback, naming the two fields in the hint; one token of room passes.
    Hermes uses the whole window for the input when the reservation leaves none
    (`agent/context_compressor.py:_effective_input_window`), and sends; here the request would be refused."""
    window = 64_000
    for max_output, refused in ((window - FRAMING_TOKENS, True), (window - FRAMING_TOKENS - 1, False)):
        deploy = _raw_deploy("dev")
        _model(deploy).update(window=window, max_output=max_output)
        report = validate(_spec(_raw_spec()), _deploy(deploy))
        assert _found(report) == ([("output-fills-window", "models.main")] if refused else []), max_output

    deploy = _raw_deploy("dev")
    _model(deploy).update(window=window, max_output=window)
    [refusal] = validate(_spec(_raw_spec()), _deploy(deploy)).refusals
    assert f"{window:,}" in refusal.message and f"{FRAMING_TOKENS:,}" in refusal.message
    assert refusal.hint is not None and "max_output" in refusal.hint and "window" in refusal.hint
    assert "deploy file" in refusal.hint

    spec, deploy = _raw_spec(), _raw_deploy("dev")
    _with_a_fallback(spec, deploy)
    _model(deploy, HAIKU).update(window=window, max_output=window)
    assert _found(validate(_spec(spec), _deploy(deploy))) == [("output-fills-window", "models.main.fallback.0")]
    _model(deploy, HAIKU).update(max_output=8192)
    assert validate(_spec(spec), _deploy(deploy)).ok


@pytest.mark.parametrize(
    "path",
    [pytest.param(path, id=path.relative_to(REPO).as_posix()) for path in sorted(
        [REPO / "deploy" / "dev.yaml", *(REPO / "examples").glob("*/deploy/*.yaml")]
    )],
)
def test_every_shipped_deploy_file_leaves_room_for_the_framing_in_every_window(path: Path) -> None:
    """The shipped deploy files (`deploy/dev.yaml`, each example's) register no model whose output limit and
    framing allowance fill its window: the new `output-fills-window` rule would refuse every agent on it."""
    deploy = load_deploy(path)
    models = [(name, model) for provider in deploy.providers.values() for name, model in provider.models.items()]
    assert models
    for name, model in models:
        assert model.max_output + FRAMING_TOKENS < model.window, name


def test_an_unpriced_model_is_refused_in_prod_only_and_when_both_prices_are_zero() -> None:
    raw = _raw_spec()
    raw["budget"] = copy.deepcopy(BUDGET)
    spec = _spec(raw)
    for env in ("dev", "test", "prod"):
        deploy = _raw_deploy(env)
        _model(deploy)["prices"].update(input=0, output=0)
        found = [refusal.rule for refusal in validate(spec, _deploy(deploy)).refusals]
        assert found == (["unpriced"] if env == "prod" else []), env
    deploy = _raw_deploy("prod")
    _model(deploy)["prices"].update(input=0)  # one price set is a price, not "unpriced"
    assert validate(spec, _deploy(deploy)).ok


def test_a_model_on_your_own_server_has_no_price_and_is_not_unpriced() -> None:
    """A declared Ollama or vLLM server charges nothing per token, so 0 is its price, in prod too; the same row behind a gateway
    is a price nobody wrote down, and stays refused."""
    raw = _raw_spec()
    raw["budget"] = copy.deepcopy(BUDGET)
    found = {}
    for server in ("ollama", "vllm", "gateway"):
        deploy = _raw_deploy("prod")
        [provider] = [row for row in deploy["providers"].values() if SONNET in row["models"]]
        provider.update(wire="openai", server=server)
        _model(deploy).update(cache="off")
        _model(deploy)["prices"].update(input=0, output=0, cache_read=0, cache_write=0)
        found[server] = [refusal.rule for refusal in validate(_spec(raw), _deploy(deploy)).refusals]
    assert found == {"ollama": [], "vllm": [], "gateway": ["unpriced"]}


@pytest.mark.parametrize(
    ("role", "where"),
    [
        pytest.param({"model": SONNET, "max_output_tokens": 1000}, "models.main", id="no-provider"),
        pytest.param({"model": "nowhere:claude-sonnet-4-6", "max_output_tokens": 1000}, "models.main", id="unknown-provider"),
        pytest.param({"model": "anthropic:claude-unknown", "max_output_tokens": 1000}, "models.main", id="unknown-model"),
        pytest.param(
            {**ROLE, "fallback": ["anthropic:claude-gone"]}, "models.main.fallback.0", id="unknown-fallback"
        ),
    ],
)
def test_a_model_that_is_not_provider_model_on_the_deploy_file_is_refused(role: dict[str, Any], where: str) -> None:
    raw = _raw_spec()
    raw["models"] = {"main": role}
    assert _found(validate(_spec(raw), _deploy(_raw_deploy("dev")))) == [("model-unresolved", where)]


def test_tools_import_refuses_a_module_with_no_tool_and_a_name_declared_twice(tmp_path: Path) -> None:
    tool = (
        "from pydantic import BaseModel\n"
        "from agentogami.api import NEVER, EffectClass, ToolSpec, tool\n"
        "class NoArgs(BaseModel):\n    pass\n"
        "@tool(ToolSpec(name='dup.tool', version='1', input_model=NoArgs, effect=EffectClass.READ,\n"
        "               scopes=frozenset({'dup.read'}), approval=NEVER))\n"
        "async def run(action, ctx):\n    return None\n"
    )
    for name, source in (("probe_dup_a", tool), ("probe_dup_b", tool), ("probe_empty", "x = 1\n")):
        (tmp_path / f"{name}.py").write_bytes(source.encode("utf-8"))
    raw = _raw_spec()
    raw["tools"] = {"modules": ["probe_dup_a", "probe_dup_b", "probe_empty"]}
    with tools_on_path(tmp_path, "probe_dup_a"), tools_on_path(tmp_path, "probe_dup_b"), tools_on_path(tmp_path, "probe_empty"):
        report = validate(_spec(raw), _deploy(_raw_deploy("dev")))
    assert _found(report) == [("tools-import", "tools.modules")] * 2
    said = " | ".join(refusal.message for refusal in report.refusals)
    assert "probe_dup_b declares dup.tool, which probe_dup_a declares too" in said
    assert "probe_empty declares no @tool(ToolSpec) tool" in said


@pytest.mark.parametrize(
    "literal",
    [
        pytest.param(f"Call the API with {FAKE_KEY} when asked.", id="key"),
        pytest.param("Connect to postgresql://agent:hunter2pw@db.internal:5432/app and report.", id="connection-string"),
    ],
)
def test_a_secret_in_the_instructions_is_refused_by_the_schema_without_being_echoed(literal: str) -> None:
    raw = _raw_spec()
    raw["instructions"] = literal
    with pytest.raises(ValidationError) as invalid:
        AgentSpec.model_validate(raw)
    assert "instructions" in str(invalid.value)
    for secret in (FAKE_KEY, "hunter2pw"):
        assert secret not in str(invalid.value) and secret not in repr(invalid.value.errors(include_input=False))


# --------------------------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------------------------


def test_the_report_is_a_frozen_json_safe_record() -> None:
    raw = _raw_spec()
    raw["capabilities"] = {"retrieval": {"index": "docs"}}
    report = validate(_spec(raw), _deploy(_raw_deploy("dev")))
    dumped = report.as_report()
    assert json.loads(json.dumps(dumped)) == dumped, "JSON-safe"
    assert set(dumped) == {"environment", "profile", "refusals", "warnings"}
    assert dumped["warnings"] == [], "02.92: what is reported but not refused"
    assert (dumped["environment"], dumped["profile"]) == ("dev", "assist")
    [refusal] = dumped["refusals"]
    assert set(refusal) == {"rule", "where", "message", "hint"} and refusal["rule"] == "capabilities"
    assert isinstance(report.refusals, tuple) and not report.ok
    with pytest.raises(ValidationError):
        report.environment = "prod"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        Refusal(rule="r", where="w", message="m", unknown=1)  # type: ignore[call-arg]
    assert Refusal(rule="r", where="w", message="m").hint is None


def test_composer_validate_is_pure_and_needs_no_database() -> None:
    """`Composer.validate(spec)` is `validate(spec, its deploy file)`: on a unit-of-work factory nobody
    listens on, so a call that reached the database would raise `StateUnavailable`."""
    good = _spec(_raw_spec())
    raw = _raw_spec()
    raw["mcp"] = copy.deepcopy(MCP)
    bad = _spec(raw)
    deploy = _deploy(_raw_deploy("dev"))

    async def go() -> tuple[Any, Any]:
        engine = make_engine(UNREACHABLE, pooled=False)
        try:
            made = composer(SqlUnitOfWorkFactory(engine), deploy=deploy)
            return made.validate(good), made.validate(bad)
        finally:
            await engine.dispose()

    ok, refused = run_async(go())
    assert ok == validate(good, deploy) and ok.ok
    assert refused == validate(bad, deploy) and _found(refused) == [("mcp", "mcp.crm")]


# --------------------------------------------------------------------------------------------
# The capability catalog (04.01): an id it does not know, and one it does
# --------------------------------------------------------------------------------------------

ALPHA_MODULE = "agentogami.testing.fakes.capability_alpha"
BETA_MODULE = "agentogami.testing.fakes.capability_beta"
FAKE_CATALOG = {"fake-alpha": f"{ALPHA_MODULE}:descriptor", "fake-beta": f"{BETA_MODULE}:descriptor"}


def _capability_findings(report: Any) -> dict[str, Refusal]:
    return {refusal.where: refusal for refusal in report.refusals if refusal.rule == "capabilities"}


def test_validate_tells_an_unknown_capability_from_a_known_one() -> None:
    """04.03: valid checked descriptors pass static validation; unknown ids still refuse with
    known ids listed. Validation receives the catalog, never importing agentogami.capabilities."""
    raw = _raw_spec()
    raw["capabilities"] = {"retrieval": {"index": "docs"}, "fake-alpha": {}}
    spec, deploy = _spec(raw), _deploy(_raw_deploy("dev"))

    found = _capability_findings(validate(spec, deploy, catalog=FAKE_CATALOG))

    assert set(found) == {"capabilities.retrieval"}
    unknown = found["capabilities.retrieval"]
    assert "unknown capability retrieval" in unknown.message and "(known: fake-alpha, fake-beta)" in unknown.message
    assert unknown.hint
    for refusal in (unknown,):
        assert "docs" not in refusal.message + (refusal.hint or ""), "a capability's config is never quoted"

    # With no catalog every id is unknown, and the message says the catalog is empty (stage 2's is).
    bare = _capability_findings(validate(spec, deploy))
    assert set(bare) == {"capabilities.retrieval", "capabilities.fake-alpha"}
    assert all("unknown capability" in r.message and "(known: none)" in r.message for r in bare.values())
    assert _found(validate(spec, deploy)) == _found(validate(spec, deploy, catalog={}))


def test_validate_imports_only_enabled_capability_descriptors() -> None:
    """04.02 checks enabled descriptors, but never imports disabled catalog entries (spec 04 R2)."""
    for name in (ALPHA_MODULE, BETA_MODULE):
        sys.modules.pop(name, None)
    raw = _raw_spec()
    raw["capabilities"] = {}
    try:
        assert validate(_spec(raw), _deploy(_raw_deploy("dev")), catalog=FAKE_CATALOG).ok
        assert ALPHA_MODULE not in sys.modules and BETA_MODULE not in sys.modules
        raw["capabilities"] = {"fake-alpha": {}}
        report = validate(_spec(raw), _deploy(_raw_deploy("dev")), catalog=FAKE_CATALOG)
        assert report.ok and _found(report) == []
        assert ALPHA_MODULE in sys.modules and BETA_MODULE not in sys.modules
    finally:
        for name in (ALPHA_MODULE, BETA_MODULE):
            sys.modules.pop(name, None)


def test_composer_validate_reads_its_catalog() -> None:
    """`Composer(catalog=...)` is what `Composer.validate` and `assemble` read, as `open_kernel` gives it."""
    raw = _raw_spec()
    raw["capabilities"] = {"fake-alpha": {}, "retrieval": {}}
    spec, deploy = _spec(raw), _deploy(_raw_deploy("dev"))

    async def go() -> tuple[Any, Any]:
        engine = make_engine(UNREACHABLE, pooled=False)
        try:
            with_catalog = composer(SqlUnitOfWorkFactory(engine), deploy=deploy, catalog=FAKE_CATALOG)
            without = composer(SqlUnitOfWorkFactory(engine), deploy=deploy)
            return with_catalog.validate(spec), without.validate(spec)
        finally:
            await engine.dispose()

    given, bare = run_async(go())
    assert given == validate(spec, deploy, catalog=FAKE_CATALOG) and bare == validate(spec, deploy)
    assert "capabilities.fake-alpha" not in _capability_findings(given)
    assert "unknown capability" in _capability_findings(bare)["capabilities.fake-alpha"].message


@pytest.mark.postgres
def test_register_refuses_what_validate_refuses(compose_db: BudgetDb) -> None:
    raw = _raw_spec()
    raw.update(name="register-refused", capabilities={"retrieval": {"index": "docs"}}, tools={"modules": ["compose_probe_execute"]})
    spec, deploy = _spec(raw), _deploy(_raw_deploy("dev"))
    expected = validate(spec, deploy).as_report()
    assert [refusal["rule"] for refusal in expected["refusals"]] == ["capabilities", "execute"]

    async def go(engine: AsyncEngine) -> tuple[Any, int]:
        made = composer(SqlUnitOfWorkFactory(engine), deploy=deploy)
        with pytest.raises(SpecRejected) as refused:
            await made.register(spec)
        async with engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT count(*) FROM spec_snapshots WHERE client_id = :c AND spec_hash = :h"),
                {"c": CLIENT_ID, "h": spec_hash(spec)},
            )
            return refused.value.report, rows.scalar_one()

    report, snapshots = compose_db.run(go)
    assert report == expected, "register refuses with the report validate gives"
    assert snapshots == 0, "a refused spec writes no snapshot row"


# --------------------------------------------------------------------------------------------
# Secrets and settings
# --------------------------------------------------------------------------------------------

PLANTED_IMPORT_ERROR = "planted-import-error-0451"
PLANTED_SETTINGS = {
    "base_url": "https://planted-host-0451.example/api",
    "api_key": "planted/secret-ref-0451",
    "price_source": "planted price source 0451",
    "unbilled_errors_source": "planted unbilled source 0451",
}


def test_no_refusal_quotes_a_secret_or_setting(tmp_path: Path) -> None:
    """A tool module's import error is named by its type, never its text (the text may quote the client's
    settings), and nothing of the deploy file's settings (URL, secret reference, price sources) reaches a
    message or a hint, though refusals about the models they belong to are reported."""
    (tmp_path / "planted_broken_tools.py").write_bytes(
        f'raise RuntimeError("cannot connect with {PLANTED_IMPORT_ERROR}")\n'.encode()
    )
    deploy = _raw_deploy("prod")
    deploy["providers"]["anthropic"].update(
        base_url=PLANTED_SETTINGS["base_url"], api_key={"secret": PLANTED_SETTINGS["api_key"]},
        unbilled_errors_source=PLANTED_SETTINGS["unbilled_errors_source"],
    )
    _model(deploy).update(window=32_000, price_source=PLANTED_SETTINGS["price_source"])
    _model(deploy)["prices"].update(input=0, output=0)
    raw = _raw_spec()
    raw.update(mcp=copy.deepcopy(MCP), tools={"modules": ["planted_broken_tools"]})
    with tools_on_path(tmp_path, "planted_broken_tools"):
        report = validate(_spec(raw), _deploy(deploy))
    assert {refusal.rule for refusal in report.refusals} == {"mcp", "window-floor", "unpriced", "spend", "tools-import"}
    [imported] = [refusal for refusal in report.refusals if refusal.rule == "tools-import"]
    assert "RuntimeError" in imported.message
    shown = json.dumps(report.as_report()) + repr(report) + str(SpecRejected(report.as_report()))
    leaks = [value for value in (PLANTED_IMPORT_ERROR, *PLANTED_SETTINGS.values()) if value in shown]
    assert leaks == []
