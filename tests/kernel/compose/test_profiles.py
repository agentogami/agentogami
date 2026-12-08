"""T02.92: the profile files and what `validate` asks them (compose-context.md section 4 "profiles/assist.yaml,
profiles/act.yaml" and section 5 row 02.92, section 6 T02.92; design section 10.3 L1026-1053, section 9.1 L915-921;
(2), dispatch-policy.md L47; docs/REFERENCE-PARAMETERS.md section 1 and section 15).

Profiles are data: `agentogami/profiles/assist.yaml` and `act.yaml`, each adding to the one before.
`load_profile` reads and stacks them; `validate` asks the resolved profile what it admits.

- `test_profiles_load`: both load; `act` has every effect of `assist` (stacked) and its defaults, unless
  `act.yaml` overrides one; a cycle in `includes` is refused.
- `test_packaged_act_passes_with_its_host_requirements`: the verified packaged profile passes in every environment.
- `test_act_refused_outside_dev`: a planted unverified `act` is refused in `test` and `prod` (rule `profile`),
  warned in `dev` (`profile-unverified`); unbuilt `research` and `operator` are refused everywhere.
- `test_assist_rules_follow_the_profile_file`: the three `*-under-assist` rules refuse under `assist` and pass
  under `act`, and they follow a profile file planted in place of the packaged ones.
- `test_run_limits_fill_omitted_fields`: a spec's omitted limits come from the profile's defaults.
- `test_the_profile_rule_comes_first`: the profile decides what the later rules admit, so its refusal leads.

The defaults' values are pinned to REFERENCE-PARAMETERS in `tests/test_config_conformance.py`
(`TestProfileDefaults`). Nothing here uses a database.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from importlib import resources
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_validate import APPROVAL, BUDGET, MCP, SONNET, _deploy, _found, _model, _raw_deploy, _raw_spec, _reviewed, _spec

from agentogami.contracts import EffectClass, Profile
from agentogami.kernel.compose import ValidationReport, validate
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.compose import profiles as profiles_module
from agentogami.kernel.compose.profiles import (
    ProfileError,
    ProfileNotBuilt,
    RunLimitNumbers,
    load_profile,
    resolve_profile,
)

WRITES = {EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE, EffectClass.WRITE_UNSAFE}
EVERY_DEFAULT = {
    "model_requests": 11, "tool_calls": 12, "active_time_s": 13, "deadline_s": 14, "max_policy_denials": 15, "max_depth": 16,
}
"""A complete set of defaults for a planted profile file: numbers no real default has."""


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------


def _write_profile(folder: Path, stem: str, **fields: Any) -> None:
    """`<stem>.yaml` in `folder`: a valid assist-like file named `stem`, with `fields` over it."""
    content: dict[str, Any] = {
        "name": stem, "includes": [], "effects": ["read"], "approvals": False, "requires": [],
        "recovery": "L1", "verified": True, "defaults": dict(EVERY_DEFAULT),
    }
    content.update(fields)
    (folder / f"{stem}.yaml").write_bytes(yaml.safe_dump(content, sort_keys=False).encode("utf-8"))


def _packaged_text(name: str) -> str:
    return (resources.files("agentogami") / "profiles" / f"{name}.yaml").read_text(encoding="utf-8")


@pytest.fixture
def planted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """An empty folder that `load_profile` reads in place of the packaged one, for one test. The cache is
    cleared on both sides, so no resolved profile outlives the test that planted it."""
    monkeypatch.setattr(profiles_module, "_PACKAGED", tmp_path)
    load_profile.cache_clear()
    yield tmp_path
    load_profile.cache_clear()


def _report(profile: str, env: str, **spec_changes: Any) -> ValidationReport:
    """The report for the assist example under `profile` in `env`, with a budget `test` and `prod` accept."""
    raw = _raw_spec()
    raw.update(profile=profile, budget=copy.deepcopy(BUDGET), **spec_changes)
    return validate(_spec(raw), _deploy(_raw_deploy(env)), act_requirements=act_requirements())


# --------------------------------------------------------------------------------------------
# T02.92
# --------------------------------------------------------------------------------------------


def test_profiles_load(tmp_path: Path) -> None:
    assist, act = load_profile(Profile.ASSIST), load_profile(Profile.ACT)
    assert (assist.profile, act.profile) == (Profile.ASSIST, Profile.ACT)
    assert load_profile(Profile.ASSIST) is assist, "cached per profile"

    # Stacked: act has every effect of assist, and adds the writes and `unknown`, never EXECUTE.
    assert assist.effects == {EffectClass.READ}
    assert act.effects > assist.effects
    assert act.effects - assist.effects == WRITES | {EffectClass.UNKNOWN}
    assert EffectClass.EXECUTE not in act.effects
    assert (assist.approvals, act.approvals) == (False, True)
    assert (assist.recovery, act.recovery) == ("L1", "L2")
    assert assist.requires == () and "postgres" in act.requires
    assert (assist.verified, act.verified) == (True, True), "spec 03.25 verifies the packaged act implementation"

    # act's defaults are assist's unless act.yaml overrides one.
    overrides = yaml.safe_load(_packaged_text("act")).get("defaults") or {}
    assert set(overrides) <= set(RunLimitNumbers.model_fields)
    for field in RunLimitNumbers.model_fields:
        assert getattr(act.defaults, field) == overrides.get(field, getattr(assist.defaults, field)), field

    # A cycle in `includes` is refused, and so is a profile that includes itself; the error names the loop.
    _write_profile(tmp_path, "assist", includes=["act"])
    _write_profile(tmp_path, "act", includes=["assist"], effects=["write_unsafe"])
    with pytest.raises(ProfileError, match=r"assist -> act -> assist") as cycle:
        resolve_profile(Profile.ASSIST, tmp_path)
    assert not isinstance(cycle.value, ProfileNotBuilt)
    with pytest.raises(ProfileError, match=r"act -> assist -> act"):
        resolve_profile(Profile.ACT, tmp_path)
    _write_profile(tmp_path, "assist", includes=["assist"])
    with pytest.raises(ProfileError, match=r"assist -> assist"):
        resolve_profile(Profile.ASSIST, tmp_path)
    # The same two files without the loop resolve: it is the loop that is refused.
    _write_profile(tmp_path, "assist")
    assert resolve_profile(Profile.ACT, tmp_path).effects == {EffectClass.READ, EffectClass.WRITE_UNSAFE}


def test_packaged_act_passes_with_its_host_requirements() -> None:
    """Profile verification admits the selected profile to the remaining deployment checks (03.25)."""
    for env in ("dev", "test", "prod"):
        report = _report("act", env)
        assert report.profile is Profile.ACT
        assert report.ok and report.refusals == () and report.warnings == (), (env, report)


def test_act_refused_outside_dev(planted: Path) -> None:
    """An actually unverified profile still refuses test/prod and warns in dev (design section 10.3 L1031)."""
    (planted / "assist.yaml").write_bytes(_packaged_text("assist").encode("utf-8"))
    fields = yaml.safe_load(_packaged_text("act"))
    _write_profile(planted, "act", **{**fields, "verified": False})
    for env in ("test", "prod"):
        report = _report("act", env)
        assert _found(report) == [("profile", "profile")], env
        assert not report.ok and report.warnings == ()
        [refusal] = report.refusals
        assert "spec 03" in refusal.message and "act" in refusal.message
        assert refusal.hint and "dev" in refusal.hint
        assert _report("assist", env).ok, "the same spec under assist is fine"

    report = _report("act", "dev")
    assert report.ok and report.refusals == (), "dev does not refuse act"
    [warning] = report.warnings
    assert (warning.rule, warning.where) == ("profile-unverified", "profile")
    assert "spec 03" in warning.message and warning.hint
    assert report.as_report()["warnings"] == [warning.model_dump(mode="json")], "as_report carries both"
    assert _report("assist", "dev").warnings == ()

    # research and operator have no file in stage 2 (spec 04): refused in all three environments.
    for profile in ("research", "operator"):
        for env in ("dev", "test", "prod"):
            report = _report(profile, env)
            assert _found(report) == [("profile", "profile")], (profile, env)
            assert report.warnings == () and not report.ok
            assert "spec 04" in report.refusals[0].message and profile in report.refusals[0].message


_ASSIST_RULES = [
    pytest.param("write-under-assist", "tools.probe.write", {"tools": {"modules": ["compose_probe_write"]}}, id="write"),
    pytest.param(
        "unclassified-under-assist", "tools.probe.unknown", {"tools": {"modules": ["compose_probe_unknown"]}}, id="unknown"
    ),
    pytest.param("approval-under-assist", "policy.approvals.probe.deps", {"policy": APPROVAL}, id="approval"),
]


@pytest.mark.parametrize(("rule", "where", "changes"), _ASSIST_RULES)
def test_assist_rules_follow_the_profile_file(
    rule: str, where: str, changes: dict[str, Any], planted: Path
) -> None:
    # The packaged files: refused under assist, passes under verified act.
    for name in ("assist", "act"):
        (planted / f"{name}.yaml").write_bytes(_packaged_text(name).encode("utf-8"))
    refused = _report("assist", "dev", **changes)
    assert _found(refused) == [(rule, where)]
    assert refused.refusals[0].message and "act profile" in (refused.refusals[0].hint or "")
    assert "spec 03" in (refused.refusals[0].hint or ""), "the hint identifies the profile implementation's spec"
    # An unknown tool asks on every call, so under a profile that admits approvals it needs a reviewer rule
    #; under assist that rule is itself refused, so only the admitting profiles get one.
    reviewed = {**changes, "policy": _reviewed("probe.unknown")} if rule == "unclassified-under-assist" else changes
    under_act = _report("act", "dev", **reviewed)
    assert under_act.ok and under_act.warnings == ()

    # A planted assist that admits writes, `unknown` and approvals: the rule follows the file, not the name.
    load_profile.cache_clear()
    _write_profile(
        planted, "assist", effects=["read", "write_idempotent", "write_reconcilable", "write_unsafe", "unknown"],
        approvals=True, defaults={**EVERY_DEFAULT, "max_depth": 0},
    )
    assert _report("assist", "dev", **reviewed).ok, "assist admits it now"
    # A planted act that admits none of them: the same rule refuses under act.
    load_profile.cache_clear()
    _write_profile(planted, "assist", defaults={**EVERY_DEFAULT, "max_depth": 0})
    _write_profile(planted, "act", includes=["assist"], effects=[], approvals=False, verified=False, defaults={})
    narrow = _report("act", "dev", **changes)
    assert _found(narrow) == [(rule, where)]
    assert "the act profile" in narrow.refusals[0].message, "the message names the spec's profile"


def test_delegation_inherited_positive_profile_depth_is_refused(planted: Path) -> None:
    _write_profile(planted, "assist")  # EVERY_DEFAULT has depth 16, omitted by the spec.
    report = _report("assist", "dev")
    assert _found(report) == [("delegation-depth", "limits.max_depth")] * 2
    assert "explicit dev research" in report.refusals[0].message
    assert "trusted deployment" in report.refusals[1].message
    assert _report("assist", "dev", limits={"max_depth": 0}).ok


def test_run_limits_fill_omitted_fields() -> None:
    """`limits.per_run`, `limits.max_depth` and `policy.max_policy_denials` that a spec omits come from the
    profile. This is a pure function of the spec: policy's root scope (02.82) is built from it by the host
    composition (`hosts/wiring.py:open_kernel`, 02.42a)."""
    assist, act = load_profile(Profile.ASSIST), load_profile(Profile.ACT)
    raw = _raw_spec()
    raw.pop("limits")  # the example sets its own limits; this spec omits every one
    omits = _spec(raw)
    assert omits.limits.per_run.model_requests is None and omits.policy.max_policy_denials is None
    assert assist.run_limits(omits) == assist.defaults
    assert act.run_limits(omits) == act.defaults, "an act spec's omitted fields come from the act profile"
    assert isinstance(assist.run_limits(omits), RunLimitNumbers)

    # A spec that sets one keeps it, and only that one: the number is the spec's, the rest the profile's.
    for field, spec_change, expected in (
        ("model_requests", {"limits": {"per_run": {"model_requests": 7}}}, 7),
        ("tool_calls", {"limits": {"per_run": {"tool_calls": 9}}}, 9),
        ("active_time_s", {"limits": {"per_run": {"active_time_s": 120.0}}}, 120.0),
        ("deadline_s", {"limits": {"per_run": {"deadline": "2h"}}}, 7200),
        ("max_policy_denials", {"policy": {"max_policy_denials": 1}}, 1),
        ("max_depth", {"limits": {"max_depth": 2}}, 2),
    ):
        got = assist.run_limits(_spec({**raw, **spec_change}))
        assert getattr(got, field) == expected, field
        others = {name: value for name, value in got.model_dump().items() if name != field}
        assert others == {name: value for name, value in assist.defaults.model_dump().items() if name != field}, field

    # The spec's own `0` is a number too (a spec may say no delegation, or a zero allowance): not "omitted".
    assert assist.run_limits(_spec({**raw, "limits": {"max_depth": 0}})).max_depth == 0
    # Deadlines count seconds in every unit the spec's duration has.
    for text, seconds in (("30s", 30), ("5m", 300), ("24h", 86_400), ("3d", 259_200)):
        assert assist.run_limits(_spec({**raw, "limits": {"per_run": {"deadline": text}}})).deadline_s == seconds, text


def test_the_profile_rule_comes_first(planted: Path) -> None:
    """The profile decides what the later rules admit, so its refusal leads the report, and the rules that
    do not depend on it (here `mcp`, `capabilities` and `window-floor`) still follow, in the table's order."""
    (planted / "assist.yaml").write_bytes(_packaged_text("assist").encode("utf-8"))
    fields = yaml.safe_load(_packaged_text("act"))
    _write_profile(planted, "act", **{**fields, "verified": False})
    spec, deploy = _raw_spec(), _raw_deploy("prod")
    spec.update(profile="act", budget=copy.deepcopy(BUDGET), mcp=copy.deepcopy(MCP))
    spec["capabilities"] = {"retrieval": {"index": "docs"}}
    _model(deploy, SONNET).update(window=32_000)
    assert _found(validate(_spec(spec), _deploy(deploy), act_requirements=act_requirements())) == [
        ("profile", "profile"),
        ("mcp", "mcp.crm"),
        ("capabilities", "capabilities.retrieval"),
        ("window-floor", "models.main"),
    ]
    # An unbuilt profile has nothing to ask, so the under-assist rules say nothing about its tools.
    spec["profile"] = "research"
    spec["tools"] = {"modules": ["compose_probe_write", "compose_probe_unknown"]}
    found = _found(validate(_spec(spec), _deploy(deploy)))
    assert found[0] == ("profile", "profile")
    assert not [rule for rule, _ in found if rule.endswith("-under-assist")], found


# --------------------------------------------------------------------------------------------
# The profile file is closed data
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        pytest.param({"extra_key": 1}, "extra_key", id="unknown-key"),
        pytest.param({"effects": ["read", "teleport"]}, "effects", id="unknown-effect"),
        pytest.param({"recovery": "L9"}, "recovery", id="unknown-recovery-level"),
        pytest.param({"approvals": "yes"}, "approvals", id="approvals-not-a-bool"),
        pytest.param({"verified": 1}, "verified", id="verified-not-a-bool"),
        pytest.param({"defaults": {"max_policy_denials": 0}}, "max_policy_denials", id="zero-denials"),
        pytest.param({"defaults": {"model_requests": 1.5}}, "model_requests", id="fractional-count"),
        pytest.param({"defaults": {"tool_calls": float("inf")}}, "tool_calls", id="infinite-count"),
        pytest.param({"defaults": {"active_time_s": float("inf")}}, "active_time_s", id="infinite-time"),
        pytest.param({"defaults": {"deadline_s": -1}}, "deadline_s", id="negative-deadline"),
        pytest.param({"defaults": {"unknown_limit": 1}}, "unknown_limit", id="unknown-default"),
        pytest.param({"name": "act"}, "name", id="name-is-not-the-file"),
        pytest.param({"includes": ["no-such-profile"]}, "includes", id="includes-an-unknown-profile"),
    ],
)
def test_a_profile_file_is_closed(fields: dict[str, Any], problem: str, tmp_path: Path) -> None:
    _write_profile(tmp_path, "assist", **fields)
    with pytest.raises(ProfileError) as refused:
        resolve_profile(Profile.ASSIST, tmp_path)
    assert problem in str(refused.value) and "assist" in str(refused.value)


def test_a_base_profile_must_give_every_default(tmp_path: Path) -> None:
    """`act` may leave defaults out because `assist` gives them; a profile with nothing before it may not."""
    _write_profile(tmp_path, "assist", defaults={"model_requests": 5})
    with pytest.raises(ProfileError, match=r"tool_calls"):
        resolve_profile(Profile.ASSIST, tmp_path)


def test_a_stack_is_only_as_verified_as_its_least_verified_profile(tmp_path: Path) -> None:
    """A profile cannot make the profiles it includes verified: `verified` is the stack's, and approvals
    and requirements only add (design section 10.3: each profile adds to the one before)."""
    _write_profile(tmp_path, "assist", verified=False, approvals=True, requires=["postgres"], recovery="L2")
    _write_profile(tmp_path, "act", includes=["assist"], verified=True, approvals=False, requires=["scanner"], recovery="L1")
    stacked = resolve_profile(Profile.ACT, tmp_path)
    assert (stacked.verified, stacked.approvals) == (False, True)
    assert stacked.requires == ("postgres", "scanner")
    assert stacked.recovery == "L2", "a later profile never lowers the recovery level"


def test_a_profile_without_a_file_is_not_built(tmp_path: Path) -> None:
    for profile in (Profile.RESEARCH, Profile.OPERATOR):
        with pytest.raises(ProfileNotBuilt, match=rf"{profile.value}.*spec 04") as refused:
            resolve_profile(profile, tmp_path)
        assert isinstance(refused.value, ProfileError)
    operator = load_profile(Profile.OPERATOR)
    assert operator.defaults.max_depth == 0
    assert EffectClass.EXECUTE in operator.effects and 'execution-backend' in operator.requires
    assert operator.verified is True, 'activation requires independently reviewed native proof'
    research = load_profile(Profile.RESEARCH)
    assert research.verified is True and research.defaults.max_depth == 0
    assert research.effects == load_profile(Profile.ACT).effects
    from brain.kernel import brain_agentspec
    brain = brain_agentspec()
    assert brain.profile is Profile.OPERATOR and "delegation" not in brain.capabilities
    assert brain.tools.modules == ("brain.kernel",)
    with pytest.raises(ProfileNotBuilt):
        resolve_profile(Profile.ASSIST, tmp_path)  # an empty folder has no assist either
    # act includes assist: a missing assist is named, not reported as act's own gap.
    _write_profile(tmp_path, "act", includes=["assist"])
    with pytest.raises(ProfileNotBuilt, match=r"assist"):
        resolve_profile(Profile.ACT, tmp_path)


def test_0520_operator_requires_a_current_isolated_backend_in_every_environment(tmp_path):
    from dataclasses import replace
    from agentogami.contracts import ExecLimits
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    digest = 'sha256:'+'a'*64
    host = TaskSandboxHost(image_digest=digest,image='python@'+digest,staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0,memory_bytes=64*1024*1024,max_processes=24,wall_time_s=20.0,output_bytes=4096),
        scratch_quota_bytes=5*1024*1024,manifest_limit_bytes=65536,sandbox_python='python')
    raw = _raw_spec()
    raw.update(profile='operator',budget=copy.deepcopy(BUDGET))
    for env in ('dev','test','prod'):
        binding = host.bind(units=None,fence=None,artifacts=None,clock=None,execution_scope=None,environment=env)
        def missing(execution):
            report = validate(_spec(raw),_deploy(_raw_deploy(env)),
                act_requirements=act_requirements(),execution=execution)
            return 'profile.requires.execution-backend' in {entry.where for entry in report.refusals}
        assert not missing(binding)
        assert missing(None) and missing(replace(binding,mode='local'))
        assert missing(replace(binding,environment='test' if env=='dev' else 'dev'))
