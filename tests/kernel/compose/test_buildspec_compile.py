"""T02.94: the BuildSpec -> AgentSpec compiler (compose-context.md section 5 row 02.94, section 6 T02.94; spec 01
section 4.5; as amended by ).

`to_agentspec(buildspec, meta)` compiles Studio's BuildSpec into agentogami's `AgentSpec` and a `MappingReport`
that says where every key went. It never picks `act`, never invents an effect class, emits no grant, refuses
a child looser than its parent and refuses a literal key ('s four rules).

- `test_archetype_golden[assistant, browser, coding, research]`: the compile equals its golden and the spec
  01.19 wrote by hand from the archetype; the spec round-trips through `AgentSpec.model_validate`; its
  `spec_hash` is the same over two compiles.
- `test_every_archetype_compiles_and_validates` (T05.18): each shipped archetype compiles and `validate` accepts it on
  the stack of `writer.STACKS` (profile, audience, environment) with the deployment's trusted configuration, real
  skill pins and the tools its capabilities contribute; `test_archetype_is_refused_below_its_stack` shows each
  stack's floor (a lower profile, a customer audience, a production environment, a missing deployment ceiling or
  child pin).
- `test_brain_buildspec_golden`: the brain's own BuildSpec (`clients/brain/src/brain/kernel.py:brain_buildspec`, 02.02
  part c: `BrainHost`'s plus `registered_tools` and the `max_cost_usd` dial) compiles to its golden, and stage 2's
  `validate` refuses nothing, on the brain's own dev deploy file (`clients/brain/deploy/dev.yaml`: the assist
  example's file has no provider for the brain's model). (02.42) requires a per-run spend limit and its
  currency in every environment; the dial gives both, so the `spend` refusals the earlier BuildSpec drew are gone.
- `test_buildspec_goldens_are_current`: the folder holds exactly the writer's goldens.
- 's four cases: `test_spec_cannot_grant_write_or_trust`, `test_undeclared_effect_compiles_unknown`,
  `test_child_looser_than_parent_refused`, `test_literal_key_refused`. Each refusal names the key and never
  quotes a secret.
- `test_every_buildspec_key_is_mapped`: the report covers every `_SPEC_KEYS` key, and a key added to
  `_SPEC_KEYS` without a mapping is refused.
- `test_compiler_never_picks_act`: a BuildSpec with a write tool compiles to `meta.profile` (`assist` by
  default), and `validate` refuses the write with `write-under-assist`.

No database, network or model: the compiler and `validate` are pure (validate imports the probe tool
modules of this folder, which pytest puts on `sys.path`).
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path
from typing import Any

import buildspec_golden_writer as writer
import pytest
import yaml
from compose_harness import AGENT_YAML, DEV_YAML

from agentogami import buildspec_schema as buildspec
from agentogami.buildspec_schema import BuildSpecError, load_archetype
from agentogami.buildspec_compile import (
    BuildSpecCompileError,
    CompileMeta,
    MappingEntry,
    MappingReport,
    McpToolRecord,
    to_agentspec,
)
from agentogami.contracts import AgentSpec, EffectClass, PolicySpec, Profile
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.compose import DeploySpec, load_deploy, spec_hash, validate

ARCHETYPE_FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "golden" / "archetypes"
BRAIN_DEV_YAML = Path(__file__).resolve().parents[3] / "clients" / "brain" / "deploy" / "dev.yaml"

PIN = "sha256:" + "0" * 64
FAKE_KEY = "sk-" + "a1b2c3d4e5f6" * 4  # a literal fake, never a real credential
PLAIN_KEY = "a1b2c3d4e5f6a7b8c9d0"  # no known prefix: refused because its key names a secret
PASSWORD = "hunter2-literal"  # a fake password in a URL or a connection string
HEX_KEY = "9f86d081884c7d659a2feaa0c55ad015"  # a fake 32-digit hex secret
BASIC_CREDENTIALS = "dXNlcjpodW50ZXIy"  # a fake base64 `Basic` credential
SERVER = {"name": "crm", "kind": "streamableHttp", "url": "https://mcp.example.test/crm"}
HELPER = {
    "name": "reader",
    "description": "Reads the notes.",
    "system_prompt": "You read the notes and report what they say.",
    "tools": ["notes.read"],
}


# --------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------


def _meta(**changes: Any) -> CompileMeta:
    return dataclasses.replace(writer.archetype_meta("probe"), **changes)


def _spec(**keys: Any) -> dict[str, Any]:
    """A small BuildSpec: version 1, a prompt, and `keys`."""
    return {"v": 1, "system_prompt": "You help with notes.", **keys}


def _dev() -> DeploySpec:
    return DeploySpec.model_validate(yaml.safe_load(DEV_YAML.read_text(encoding="utf-8")))


def _rules(spec: AgentSpec, deploy: DeploySpec | None = None) -> list[str]:
    return [refusal.rule for refusal in validate(spec, deploy or _dev()).refusals]


def _refused(spec: dict[str, Any], meta: CompileMeta | None = None) -> str:
    with pytest.raises(BuildSpecError) as caught:
        to_agentspec(spec, meta or _meta())
    return str(caught.value)


def _entry(report: MappingReport, key: str) -> MappingEntry:
    (entry,) = [entry for entry in report.entries if entry.key == key]
    return entry


def _golden(name: str) -> str:
    return (writer.GOLDEN_DIR / writer.file_name(name)).read_text(encoding="utf-8")


# --------------------------------------------------------------------------------------------
# Goldens
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", writer.ARCHETYPES)
def test_archetype_golden(name: str) -> None:
    spec, report = to_agentspec(load_archetype(name), writer.archetype_meta(name))

    golden = _golden(name)
    assert writer.render(spec, report) == golden, f"run `{writer.REGENERATE}`"
    # 01.19's fixture, written by hand row by row from the archetype, is the spec the compiler must produce.
    fixture = yaml.safe_load((ARCHETYPE_FIXTURES / f"{name}.agent.yaml").read_text(encoding="utf-8"))
    if name == "browser":
        assert spec.model_dump(mode="json") == AgentSpec.model_validate(fixture).model_dump(mode="json")
    else:
        assert {"memory": {}}.items() <= spec.model_dump(mode="json")["capabilities"].items()
        assert spec.skills == (writer.archetype_meta(name).skill_pins if "skills" in load_archetype(name)["toggles"] else ())
    # It round-trips, and two compiles hash alike.
    assert AgentSpec.model_validate(json.loads(golden)["agentspec"]) == spec
    assert AgentSpec.model_validate_json(spec.model_dump_json()) == spec
    again, _ = to_agentspec(load_archetype(name), writer.archetype_meta(name))
    assert spec_hash(again) == spec_hash(spec)
    # No grant: the profile and the audience are the meta's, a person's recorded choices, never a key.
    assert spec.policy == PolicySpec()
    assert spec.profile is writer.STACKS[name]["profile"]
    assert spec.audience == writer.STACKS[name]["audience"]


# --------------------------------------------------------------------------------------------
# T05.18: every archetype compiles and validates
# --------------------------------------------------------------------------------------------


class _NoBackend:
    async def run(self, request: Any, limits: Any) -> Any:
        raise AssertionError("validation must not execute")

    async def result(self, op_id: str) -> Any:
        raise AssertionError("validation must not look up")


def _exec_tools() -> list[Any]:
    from agentogami.capabilities.exec.runner import make_code_tool, make_tool

    return [make_tool(timeout_s=600.0), make_code_tool(timeout_s=600.0)]


def _archetype_root(folder: Path) -> tuple[Path, dict[str, Any]]:
    """A client package with one real skill, and the pin the deployment's agent.yaml would carry for it."""
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    from compose_harness import EXAMPLE

    root = Path(shutil.copytree(EXAMPLE, folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env", ".env.*")))
    skill = root / "skills" / "manual"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"---\nname: manual\ndescription: Approved manual\n---\nRead the approved guide.\n")
    return root, {"path": "skills/manual", "hash": skill_tree_pin(skill), "listed": True}


def _archetype_deploy(env: str = "dev", *, ceiling: int = 1) -> DeploySpec:
    raw = _dev().model_dump(mode="json")
    raw["environment"] = env
    raw["capabilities"] = {"delegation": {"max_depth": ceiling}} if ceiling else {}
    raw["budget"] = {"principal_day": {"amount": 10_000_000, "currency": "USD"}}  # tasks needs a principal day allowance
    return DeploySpec.model_validate(raw)


def _archetype_refusals(name: str, folder: Path, *, profile: Profile | None = None, audience: str | None = None,
                        env: str | None = None, ceiling: int = 1, configs: dict[str, Any] | None = None) -> list[str]:
    """The rules that refuse `name` compiled for a stack: compose's check on the spec (real skill pins, the
    catalog, the act requirements and an isolated execution binding) and the rules that judge the tools its
    capabilities contribute at assembly (memory's writes, exec's EXECUTE tools)."""
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.memory.adapter import make_parts
    from agentogami.contracts import ExecLimits
    from agentogami.kernel.compose.validation import _contributed_tools
    from agentogami.kernel.dispatch.execution import _ExecutionBinding
    from compose_harness import composer

    stack = writer.STACKS[name]
    env = env or stack["env"]
    root, pin = _archetype_root(folder)
    meta = dataclasses.replace(
        writer.archetype_meta(name), skill_pins=(pin,), profile=profile or stack["profile"],
        audience=audience or stack["audience"], capability_configs=configs if configs is not None else writer.TRUSTED)
    spec, _ = to_agentspec(load_archetype(name), meta)
    tools = (list(make_parts(object(), agent_notes=spec.capabilities["memory"].get("agent_notes", False)).tools)
             if "memory" in spec.capabilities else [])
    tools += _exec_tools() if "exec" in spec.capabilities else []
    binding = _ExecutionBinding(
        _NoBackend(), "isolated",
        ExecLimits(cpus=1, memory_bytes=64, max_processes=1, wall_time_s=10, output_bytes=1024),
        {binding.spec.name: lambda action: None for binding in tools}, env)
    deploy = _archetype_deploy(env, ceiling=ceiling)
    made = composer(None, deploy=deploy, catalog=CATALOG, client_root=root)
    made._execution = binding
    return [refusal.rule for refusal in made.validate(spec).refusals] + [
        refusal.rule for refusal in _contributed_tools(spec, env, tools, execution=binding, owner="memory")]


def test_every_archetype_compiles_and_validates(tmp_path: Path) -> None:
    names = buildspec.list_archetypes()
    # A new preset needs a row in writer.STACKS (where it validates) before it ships.
    assert names == sorted(writer.STACKS) == sorted(writer.ARCHETYPES)
    refused = {name: _archetype_refusals(name, tmp_path / name) for name in names}
    assert refused == {name: [] for name in names}


def test_archetype_is_refused_below_its_stack(tmp_path: Path) -> None:
    def refusals(name: str, case: str, **changes: Any) -> list[str]:
        return _archetype_refusals(name, tmp_path / f"{name}-{case}", **changes)

    # memory_write and memory_edit are writes under approval: assist admits neither, and validate now says so itself.
    # (with the agent-wide notes on; the default, a person's own memory only, is admitted below.)
    notes = {**writer.TRUSTED, "memory": {"agent_notes": True}}
    assert set(refusals("assistant", "assist-notes", profile=Profile.ASSIST, configs=notes)) == {
        "memory-capability", "write-under-assist", "approval-under-assist"}
    assert refusals("assistant", "assist-person", profile=Profile.ASSIST) == [], \
        "an assist agent may keep a person's own profile (no outside system, no approval)"
    # Delegation's positive depth is dev research only, within the deployment's ceiling.
    assert "delegation-depth" in refusals("research", "assist", profile=Profile.ASSIST)
    assert "delegation-depth" in refusals("research", "prod", env="prod")
    assert refusals("research", "no-ceiling", ceiling=0) == ["delegation-depth"]
    # Exec is for an explicitly internal agent on the operator stack.
    assert "exec-capability" in refusals("coding", "customer", audience="customer")
    # OPEN CONFLICT (owner to rule): puts EXECUTE on the operator stack, but a positive delegation depth is
    # allowed only under research itself (validate's `delegation-depth`, and `_ResearchPlan` at assembly), which
    # operator includes but is not. So coding, which turns both on, validates under research and not under operator.
    assert refusals("coding", "operator", profile=Profile.OPERATOR) == ["delegation-depth"]
    # An archetype with an unknown card is refused by name, never skipped (T05.18's plant).
    assert "unknown-card" in _refused({**load_archetype("browser"), "toggles": {"unknown-card": True}})
    # The deployment's trusted configuration is not optional for any capability a card needs.
    for name, missing in (("assistant", "memory"), ("research", "delegation"), ("coding", "exec"), ("coding", "tasks")):
        configs = {key: value for key, value in writer.TRUSTED.items() if key != missing}
        with pytest.raises(BuildSpecError, match="trusted deployment configuration"):
            _archetype_refusals(name, tmp_path / f"{name}-no-{missing}", configs=configs)


def test_validate_refuses_exec_without_an_internal_audience() -> None:
    """The rule itself, on a hand-written spec: the capability's audience is read statically."""
    from agentogami.capabilities.catalog import CATALOG

    base = AgentSpec.model_validate({**yaml.safe_load((AGENT_YAML).read_text(encoding="utf-8")),
                                     "capabilities": {"tasks": writer.TRUSTED["tasks"], "exec": writer.TRUSTED["exec"]}})
    deploy = _archetype_deploy()

    def rules(**changes: Any) -> list[str]:
        spec = AgentSpec.model_validate({**base.model_dump(mode="json"), **changes})
        return [r.rule for r in validate(spec, deploy, catalog=CATALOG, act_requirements=None).refusals
                if r.rule == "exec-capability"]

    assert rules() == ["exec-capability"]  # the default audience is customer
    assert rules(audience="customer", profile="operator") == ["exec-capability"]  # the profile does not make it internal
    assert rules(audience="internal") == []  # the profile and the backend are `_execute`'s and `profile.requires`' to judge


def test_capability_requires_edges_match_the_descriptors() -> None:
    """The compiler may not import capabilities, so the edges it must supply are written once and checked here."""
    import importlib

    from agentogami.buildspec_compile import _CAPABILITY_REQUIRES, CARD_CAPABILITIES
    from agentogami.capabilities.catalog import CATALOG

    for capability in sorted(set(CARD_CAPABILITIES.values())):
        module, _, attribute = CATALOG[capability].partition(":")
        descriptor = getattr(importlib.import_module(module), attribute)
        assert tuple(sorted(descriptor.requires)) == _CAPABILITY_REQUIRES.get(capability, ()), capability


def test_skills_self_authoring_is_the_exec_capabilitys_propose_skill() -> None:
    authoring = {"skills_self_authoring": True}
    # No capability of its own: without code_mode there is nothing that stages a skill proposal.
    assert "exec capability" in _refused(_spec(**authoring))
    spec, report = to_agentspec(
        _spec(toggles={"code_mode": True}, sandbox={"tier": "container"}, **authoring), _meta())
    assert {"exec", "tasks"} <= set(spec.capabilities)
    entry = _entry(report, "skills_self_authoring")
    assert entry.to == "agentspec:capabilities.exec" and "staff member" in entry.note
    off, off_report = to_agentspec(_spec(skills_self_authoring=False), _meta())
    assert _entry(off_report, "skills_self_authoring").to == "report"


def test_subagents_compile_to_delegation_with_one_level_and_the_deployments_pins() -> None:
    parent: dict[str, Any] = {"toggles": {"subagents": True},
                              "registered_tools": [{"name": "notes.read", "version": 1}]}
    meta = _meta(tool_modules={("notes.read", 1): "compose_probe_tools"}, profile=Profile.RESEARCH)
    spec, report = to_agentspec(_spec(**parent, subagents=[HELPER]), meta)
    delegation = spec.model_dump(mode="json")["capabilities"]["delegation"]
    assert delegation["helpers"] == [HELPER]
    assert delegation["allowed_specs"] == writer.TRUSTED["delegation"]["allowed_specs"]  # the deployment's pins
    assert spec.limits.max_depth == 1 and spec.profile is Profile.RESEARCH
    assert _entry(report, "meta.max_depth").to == "agentspec:limits.max_depth"
    assert _entry(report, "subagents.0").to == "agentspec:capabilities.delegation.helpers"
    # The deployment's own configuration cannot already carry helpers: they come from the BuildSpec, not both.
    both = {**writer.TRUSTED, "delegation": {**writer.TRUSTED["delegation"], "helpers": [HELPER]}}
    assert "helpers come from the BuildSpec" in _refused(_spec(**parent, subagents=[HELPER]), dataclasses.replace(meta, capability_configs=both))
    # Without the deployment's configuration there is nothing to bind: no default pin or ceiling is invented.
    bare = {key: value for key, value in writer.TRUSTED.items() if key != "delegation"}
    assert "trusted deployment configuration" in _refused(_spec(**parent), dataclasses.replace(meta, capability_configs=bare))


def test_audience_is_a_recorded_human_choice_never_a_buildspec_key() -> None:
    """The default audience is customer; a key for it is refused; the meta carries a recorded choice."""
    assert "audience" in _refused(_spec(audience="internal"))
    default, default_report = to_agentspec(_spec(), _meta())
    assert default.audience == "customer" and "meta.audience" not in {entry.key for entry in default_report.entries}
    chosen, report = to_agentspec(_spec(), _meta(audience="internal"))
    assert chosen.audience == "internal" and _entry(report, "meta.audience").to == "agentspec:audience"
    # The host's candidate step keeps it (the deployment's policy is layered over the compile, the audience is not).
    from agentogami.hosts.buildspec_candidate import _compile_candidate
    from agentogami.kernel.compose import load_agent_spec

    deployment = load_agent_spec(AGENT_YAML)
    assert _compile_candidate(_spec(), _meta(audience="internal"), deployment)[0].audience == "internal"
    assert _compile_candidate(_spec(), _meta(), deployment)[0].audience == "customer"


def test_validate_refuses_memory_tools_under_a_profile_without_writes_or_approvals() -> None:
    """The agent-wide notes (`agent_notes`) are WRITE_IDEMPOTENT and ask; assist admits neither, act admits both.
    A person's own memory (the default) writes only the agent's own database, with no approval, so assist admits it."""
    from agentogami.capabilities.catalog import CATALOG

    def rules(profile: str, config: dict) -> list[str]:
        base = AgentSpec.model_validate({**yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8")),
                                         "capabilities": {"memory": config}})
        spec = AgentSpec.model_validate({**base.model_dump(mode="json"), "profile": profile})
        return [r.rule for r in validate(spec, _archetype_deploy(), catalog=CATALOG, act_requirements=None).refusals
                if r.rule == "memory-capability"]

    assert rules("assist", {"agent_notes": True}) == ["memory-capability"]
    assert rules("assist", {}) == [], "an assist agent keeps a person's profile"
    for profile in ("act", "research", "operator"):
        assert rules(profile, {"agent_notes": True}) == [] and rules(profile, {}) == []


def test_the_assist_memory_exemption_is_for_the_memory_capabilitys_own_tools_only() -> None:
    """S4: a tool named memory_write that a tool module or another capability declares is still a write under
    `assist`: the exemption needs the tool to come from the memory capability, not only its name."""
    from agentogami.capabilities.memory.adapter import make_parts
    from agentogami.contracts import ApprovalNever, EffectClass, ToolBinding, ToolSpec
    from agentogami.kernel.compose.validation import _contributed_tools
    from pydantic import BaseModel

    spec = AgentSpec.model_validate({**yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8")),
                                     "profile": "assist", "capabilities": {"memory": {}}})
    own = list(make_parts(object(), agent_notes=False).tools)

    class Args(BaseModel):
        pass

    def impostor(name):
        return ToolBinding(spec=ToolSpec(name=name, version="1", input_model=Args, effect=EffectClass.WRITE_IDEMPOTENT,
            scopes=frozenset(), approval=ApprovalNever(), resolve_resource=lambda args, context: "x:1",
            idempotency_window_s=60.0), fn=lambda: None)

    rules = lambda tools, owner: sorted({item.rule for item in _contributed_tools(spec, "dev", tools, owner=owner)})
    assert rules(own, "memory") == [], "the capability's own person-only tools are admitted"
    assert rules([impostor("memory_write"), impostor("memory_edit")], None) == ["write-under-assist"], "a module's tool"
    assert rules([impostor("memory_write")], "retrieval") == ["write-under-assist"], "another capability's tool"
    assert rules(own, "retrieval") != [], "the memory tools declared by another owner get no exemption either"


def test_brain_buildspec_golden() -> None:
    brain = writer.brain_buildspec()
    spec, report = to_agentspec(brain, writer.brain_meta())

    golden = _golden(writer.BRAIN)
    assert writer.render(spec, report) == golden, f"run `{writer.REGENERATE}`"
    assert AgentSpec.model_validate(json.loads(golden)["agentspec"]) == spec
    again, _ = to_agentspec(writer.brain_buildspec(), writer.brain_meta())
    assert spec_hash(again) == spec_hash(spec)
    assert spec.instructions == brain["system_prompt"]
    assert spec.profile is Profile.OPERATOR  # /05.20: trusted metadata selects the accepted final stack.
    assert spec.tools.modules == ("brain.kernel",) and dict(spec.capabilities) == {} and dict(spec.mcp) == {}
    # No transcript path: Postgres holds the history (`messages`, I11), so the BuildSpec sets no `store_path`.
    assert "store_path" not in brain
    assert _entry(report, "store_path").to == "unset"
    # A spec without a per-run spend limit and its currency is refused in every environment, dev
    # included. The brain's `max_cost_usd` dial (the legacy 5.0) gives both, so it is refused by no rule, and
    # `validate` resolves its model and finds the activated brain's actual native declarations/fixtures.
    deploy = load_deploy(BRAIN_DEV_YAML)
    # The legacy BuildSpec carries no `policy:`, so the one tool that asks (`brain.build_agent`) has no reviewer
    # rule here; the shipped `clients/brain/agent.yaml` has it (`tests/clients/test_brain_client.py`).
    assert {finding.where for finding in validate(spec,deploy,act_requirements=act_requirements()).refusals} == {
        'profile.requires.execution-backend', 'policy.approvals.brain.build_agent'}


def test_buildspec_goldens_are_current() -> None:
    assert writer.check() == [], f"run `{writer.REGENERATE}`"


# --------------------------------------------------------------------------------------------

# --------------------------------------------------------------------------------------------


def test_spec_cannot_grant_write_or_trust() -> None:
    grants = [
        ("mcp.servers.0.trusted", {"mcp": {"servers": [{**SERVER, "trusted": True}]}}),
        ("registered_tools.0.read_only", {"registered_tools": [{"name": "notes.add", "version": 1, "read_only": True}]}),
        ("registered_tools.0.effect", {"registered_tools": [{"name": "notes.add", "version": 1, "effect": "read"}]}),
        ("profile", {"profile": "act"}),
        ("policy", {"policy": {"roles": {"admin": ["notes.write"]}}}),
        ("subagents.0.scopes", {"toggles": {"subagents": True}, "subagents": [{**HELPER, "scopes": ["notes.write"]}]}),
        ("rag.approval", {"toggles": {"rag_quality": True}, "rag": {"approval": "never"}}),
    ]
    for key, keys in grants:
        message = _refused(_spec(**keys))
        assert key in message and "" in message, (key, message)

    # `trusted: false` grants nothing: the server's own hints stay ignored, and no role is emitted.
    spec, report = to_agentspec(
        _spec(toggles={"mcp_auth": True}, mcp={"servers": [{**SERVER, "trusted": False}]}), _meta()
    )
    assert _entry(report, "mcp.servers.0.trusted").to == "report"
    assert spec.policy == PolicySpec()


def test_undeclared_effect_compiles_unknown() -> None:
    meta = _meta(
        mcp_tools={
            "crm": {
                "get_contact": McpToolRecord(schema=PIN, scopes=("crm.read",)),
                "find_note": McpToolRecord(schema=PIN, scopes=("crm.read",), effect=EffectClass.READ),
            }
        }
    )
    spec, report = to_agentspec(_spec(toggles={"mcp_auth": True}, mcp={"servers": [SERVER]}), meta)

    allow = spec.mcp["crm"].allow
    # The scopes of a person's record are the tools' pins in `allow`; none becomes a role (a role only
    # narrows, and the compiler emits none).
    assert allow["get_contact"].scopes == ("crm.read",)
    assert spec.policy == PolicySpec()
    assert allow["get_contact"].effect is EffectClass.UNKNOWN
    assert allow["find_note"].effect is EffectClass.READ  # a person's record declared it
    (unknown,) = [tool for tool in report.tools if tool.tool == "get_contact"]
    assert unknown.effect is EffectClass.UNKNOWN and not unknown.declared and "" in unknown.note
    (declared,) = [tool for tool in report.tools if tool.tool == "find_note"]
    assert declared.effect is EffectClass.READ and declared.declared
    # The server's URL is a deploy detail, in the report only.
    assert _entry(report, "mcp.servers.0.url").to == "deploy:mcp.crm.url"
    assert "mcp.example.test" not in spec.model_dump_json()

    # A registered tool's class is its module's ToolSpec: an `unknown` one stays unknown, and assist cannot
    # run it (validate's `unclassified-under-assist`).
    unknown_tool, _ = to_agentspec(
        _spec(registered_tools=[{"name": "probe.unknown", "version": 1}]),
        _meta(tool_modules={("probe.unknown", 1): "compose_probe_unknown"}),
    )
    assert unknown_tool.tools.modules == ("compose_probe_unknown",)
    assert "unclassified-under-assist" in _rules(unknown_tool)


def test_child_looser_than_parent_refused() -> None:
    parent: dict[str, Any] = {
        "toggles": {"subagents": True},
        "registered_tools": [{"name": "notes.read", "version": 1}],
    }
    meta = _meta(tool_modules={("notes.read", 1): "compose_probe_tools"})

    spec, _ = to_agentspec(_spec(**parent, subagents=[HELPER]), meta)
    assert spec.model_dump(mode="json")["capabilities"]["delegation"]["helpers"] == [HELPER]

    # A tool the parent lacks is refused, never narrowed away.
    for tool in ("notes.write", "ask_user", "remember"):
        message = _refused(_spec(**parent, subagents=[{**HELPER, "tools": ["notes.read", tool]}]), meta)
        assert "subagents.0.tools" in message and repr(tool) in message and "" in message, message

    # More depth or a larger limit: a helper cannot state either (resolve's closed helper keys).
    for key, value in (("max_depth", 2), ("max_turns", 500), ("subagents", [HELPER])):
        message = _refused(_spec(**parent, subagents=[{**HELPER, key: value}]), meta)
        assert repr([key]) in message, message


RAG_ON = {"toggles": {"rag_quality": True}}
MCP_ON = {"toggles": {"mcp_auth": True}}


def _http(**changes: Any) -> dict[str, Any]:
    """A BuildSpec with one MCP server that is reached over HTTP: `SERVER` with `changes`."""
    return {**MCP_ON, "mcp": {"servers": [{**SERVER, **changes}]}}


def _local(**changes: Any) -> dict[str, Any]:
    """A BuildSpec with one MCP server that runs as a local command, with `changes`."""
    return {**MCP_ON, "mcp": {"servers": [{"name": "crm", "command": "crm-mcp", **changes}]}}


# No literal credential reaches the AgentSpec or the report. Each case is the slot a refusal names
# and a BuildSpec that puts a fake secret there. The last block is review I-1: a free-map value, a URL's
# query and a flag's value hold a reference too, whatever the name of the header, the parameter or the flag.
LITERALS = [
    pytest.param(
        "rag.api_key", {**RAG_ON, "rag": {"hosted_url": "https://kb.example.test", "api_key": FAKE_KEY}}, id="rag-key-prefix"
    ),
    pytest.param(
        "rag.api_key", {**RAG_ON, "rag": {"hosted_url": "https://kb.example.test", "api_key": PLAIN_KEY}}, id="rag-key-plain"
    ),
    pytest.param(
        "mcp.servers.0.headers.Authorization",
        _http(headers={"Authorization": f"Bearer {PLAIN_KEY}"}),
        id="header-authorization",
    ),
    pytest.param(
        "mcp.servers.0.env.CRM_TOKEN", _local(env={"CRM_TOKEN": "${CRM_TOKEN}"}), id="env-reference-to-environment"
    ),
    pytest.param(
        "mcp.servers.0.url", _http(url=f"https://admin:{PASSWORD}@mcp.example.test/crm"), id="url-userinfo"
    ),
    pytest.param(
        "store_path", {"store_path": f"postgresql://agentogami:{PASSWORD}@db.example.test/agentogami"}, id="store-path"
    ),
    pytest.param("system_prompt", {"system_prompt": f"Call the CRM with the key {FAKE_KEY}."}, id="prompt"),
    pytest.param(
        "mcp.servers.0.headers.X-Authorization",
        _http(headers={"X-Authorization": f"Bearer {PLAIN_KEY}"}),
        id="header-x-authorization",
    ),
    pytest.param(
        "mcp.servers.0.headers.Proxy-Authorization",
        _http(headers={"Proxy-Authorization": f"Basic {BASIC_CREDENTIALS}"}),
        id="header-proxy-authorization",
    ),
    pytest.param(
        "mcp.servers.0.headers.X-Custom-Auth-Header",
        _http(headers={"X-Custom-Auth-Header": HEX_KEY}),
        id="header-custom-name",
    ),
    pytest.param(
        "mcp.servers.0.url", _http(url=f"{SERVER['url']}?access_token={PLAIN_KEY}"), id="url-query-access-token"
    ),
    pytest.param("mcp.servers.0.url", _http(url=f"{SERVER['url']}?api_key={PLAIN_KEY}"), id="url-query-api-key"),
    pytest.param("mcp.servers.0.url", _http(url=f"{SERVER['url']}?sig={PLAIN_KEY}"), id="url-query-sig"),
    pytest.param(
        "mcp.servers.0.url", _http(url=f"{SERVER['url']}?page=2&X-Amz-Signature={PLAIN_KEY}"), id="url-query-signature"
    ),
    pytest.param(
        "mcp.servers.0.url", _http(url=f"{SERVER['url']}?page=2#access%5Ftoken={PLAIN_KEY}"), id="url-fragment-encoded"
    ),
    pytest.param(
        "rag.hosted_url", {**RAG_ON, "rag": {"hosted_url": f"https://kb.example.test?token={PLAIN_KEY}"}}, id="rag-url-token"
    ),
    pytest.param("mcp.servers.0.args.1", _local(args=["--api-key", PLAIN_KEY]), id="args-flag-then-value"),
    pytest.param("mcp.servers.0.args.0", _local(args=[f"--token={PLAIN_KEY}"]), id="args-flag-equals-value"),
    pytest.param(
        "mcp.servers.0.env.MY_SERVICE_CREDS", _local(env={"MY_SERVICE_CREDS": PLAIN_KEY}), id="env-opaque-value"
    ),
]


@pytest.mark.parametrize(("key", "keys"), LITERALS)
def test_literal_key_refused(key: str, keys: dict[str, Any]) -> None:
    message = _refused(_spec(**keys))
    assert key in message and "" in message, message
    for secret in (FAKE_KEY, PLAIN_KEY, PASSWORD, "${CRM_TOKEN}", HEX_KEY, BASIC_CREDENTIALS):
        assert secret not in message, message


def test_references_and_plain_values_compile() -> None:
    # A reference passes, to the deploy notes; the spec holds neither it nor the URL.
    spec, report = to_agentspec(
        _spec(**RAG_ON, rag={"hosted_url": "https://kb.example.test", "api_key": {"secret": "kb/dev/api-key"}}),
        _meta(),
    )
    assert _entry(report, "rag.api_key").to == "deploy:retrieval.api_key"
    assert _entry(report, "rag.api_key").value == {"secret": "kb/dev/api-key"}
    assert "kb.example.test" not in spec.model_dump_json() and "kb/dev/api-key" not in spec.model_dump_json()
    token = {"secret": "crm/dev/token"}
    _, report = to_agentspec(_spec(**_http(headers={"Authorization": token})), _meta())
    assert _entry(report, "mcp.servers.0.headers.Authorization").value == token

    # What holds no credential still compiles, the report carrying it for a person to act on (review I-1).
    scopes = {"secret": "crm/dev/scopes"}
    plain = [
        ("a header that is a reference", _http(headers={"scopes": scopes}), "mcp.servers.0.headers.scopes", scopes),
        (
            "a query that names a page",
            _http(url=f"{SERVER['url']}?page=2"),
            "mcp.servers.0.url",
            f"{SERVER['url']}?page=2",
        ),
        (
            "a RAG query that names a page",
            {**RAG_ON, "rag": {"hosted_url": "https://kb.example.test?page=2"}},
            "rag.hosted_url",
            "https://kb.example.test?page=2",
        ),
        ("flags that take no secret", _local(args=["--verbose"]), "mcp.servers.0.args", ["--verbose"]),
        (
            "a flag whose name is plain",
            _local(args=["--log-level", "debug", "--format=json"]),
            "mcp.servers.0.args",
            ["--log-level", "debug", "--format=json"],
        ),
        ("a plain environment value", _local(env={"LOG_LEVEL": "info"}), "mcp.servers.0.env.LOG_LEVEL", "info"),
    ]
    for what, keys, entry, value in plain:
        _, report = to_agentspec(_spec(**keys), _meta())
        assert _entry(report, entry).value == value, what


# --------------------------------------------------------------------------------------------
# Coverage and profile
# --------------------------------------------------------------------------------------------


def test_every_buildspec_key_is_mapped(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every key set: each one goes somewhere (never `unset`), and the report names them all.
    full = {
        "v": 1,
        "toggles": {"skills": True, "external_memory": True, "rag_quality": True, "mcp_auth": True},
        "dials": {"max_cost_usd": 2.0, "max_wall_clock_s": 600, "max_turns": 40, "window_tokens": 200_000,
                  "max_tokens_hard": 500_000},
        "sandbox": {"tier": "none"},
        "store_path": "transcripts/agent.jsonl",
        "research": {"snapshot_id": "0123456789abcdef", "recommendations": ["budgets.R1"]},
        "enabled_cards": ["skills"],
        "auto_enabled": [],
        "system_prompt": "You help with notes.",
        "ask_user": True,
        "tenant": "acme",
        "skills_roots": ["skills"],
        "skills_self_authoring": False,
        "skills_user_root": "skills/learned",
        "memory_path": "memory/agent.jsonl",
        "rag": {"hosted_url": "https://kb.example.test", "api_key": {"secret": "kb/dev/api-key"}},
        "mcp": {"servers": [SERVER]},
        "subagents": [],
        "registered_tools": [{"name": "notes.read", "version": 1}],
    }
    assert set(full) == buildspec._SPEC_KEYS
    _, report = to_agentspec(full, _meta(tool_modules={("notes.read", 1): "compose_probe_tools"}))
    assert report.keys() == buildspec._SPEC_KEYS | {"meta"}
    for key in buildspec._SPEC_KEYS:
        assert any(entry.to != "unset" for entry in report.entries if entry.key.split(".")[0] == key), key

    # A BuildSpec that sets few keys still has every key in its report.
    _, small = to_agentspec(_spec(), _meta())
    assert small.keys() == buildspec._SPEC_KEYS | {"meta"}

    # A key added to `_SPEC_KEYS` without a mapping is refused, by name: never dropped silently.
    from agentogami import buildspec_schema
    monkeypatch.setattr(buildspec_schema, "_SPEC_KEYS", buildspec._SPEC_KEYS | {"new_setting"})
    with pytest.raises(BuildSpecCompileError, match="new_setting"):
        to_agentspec(_spec(), _meta())


def test_compiler_never_picks_act() -> None:
    writes = _spec(registered_tools=[{"name": "probe.write", "version": 1}])
    meta = _meta(tool_modules={("probe.write", 1): "compose_probe_write"})
    assert CompileMeta(name="a", version="1", model=writer.MODEL, max_output_tokens=1000).profile is Profile.ASSIST

    spec, report = to_agentspec(writes, meta)
    assert spec.profile is Profile.ASSIST
    assert spec.tools.modules == ("compose_probe_write",)
    assert _entry(report, "meta.profile").value == "assist"
    assert "write-under-assist" in _rules(spec)

    # A person's record may choose `act`; the BuildSpec cannot.
    acting, _ = to_agentspec(writes, dataclasses.replace(meta, profile=Profile.ACT))
    assert acting.profile is Profile.ACT
    assert "write-under-assist" not in _rules(acting)
    assert "" in _refused({**writes, "profile": "act"}, meta)
