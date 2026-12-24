"""`AgentSpec.trim_on_return` is the Brain's own setting: no agent it designs gets it by accident.

The Brain's spec, the deployment's when an agent is built, says `trim_on_return: true`. A built agent answers short questions, and
reading an old result again after a pause would cost it more than it saves, so it has the setting only when its own spec says
so. Nothing the Brain writes can say it: no design operation, no key of the agent folder and no BuildSpec key names it, and
neither a new draft, a preset, the client template nor either compile brings it from the deployment.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from brain import agent_folder, designer_ops

from agentogami.buildspec_schema import BuildSpecError, list_archetypes, load_archetype, resolve
from agentogami.contracts import AgentSpec
from agentogami.hosts.brain_designer_ops import new_draft
from agentogami.hosts.buildspec_candidate import _compile_candidate
from agentogami.hosts.buildspec_destination import compile_typed_draft
from agentogami.hosts.built_agent_base import default_compile_meta
from agentogami.hosts.client import load_client

ROOT = Path(__file__).resolve().parents[2]
WID = "ws_" + "b" * 12


class _Store:
    def build_profile(self, wid):
        return {"profile": "assist", "revision": 0, "actor": None}

    def build_audience(self, wid):
        return {"audience": "customer", "revision": 0, "actor": None}


@pytest.fixture(scope="module")
def deployment() -> AgentSpec:
    return load_client(ROOT / "clients" / "brain", "dev").spec


def _is_off(spec: AgentSpec) -> bool:
    return spec.trim_on_return is False and "trim_on_return" not in spec.model_dump(mode="json")


def test_the_brain_has_it_with_every_prompt_it_can_run(deployment):
    assert deployment.trim_on_return is True
    kept = sorted((ROOT / "clients" / "brain" / "rollback").glob("agent.*.yaml"))
    assert kept and all(yaml.safe_load(path.read_text(encoding="utf-8"))["trim_on_return"] is True for path in kept)


def test_a_new_design_is_built_without_it_on_the_brains_deployment(deployment):
    state = new_draft(WID, model="openai:gpt-5.4-mini", max_output_tokens=8192, currency="USD", per_run=0.5)
    assert "trim_on_return" not in state.spec
    draft = SimpleNamespace(spec=state.spec, spec_hash=state.spec_hash.removeprefix("sha256:"), evidence=None)
    built, *_ = compile_typed_draft(_Store(), WID, draft, deployment, compaction=True)
    assert _is_off(built)


def test_no_preset_names_it():
    assert [name for name in list_archetypes() if "trim_on_return" in str(load_archetype(name))] == []


def test_a_preset_built_on_the_brains_deployment_does_not_take_it_over(deployment):
    built, _ = _compile_candidate(load_archetype("browser"), default_compile_meta(deployment, name="agent", version="v1"), deployment)
    assert _is_off(built)


def test_the_client_template_and_the_examples_do_not_name_it():
    files = [*(ROOT / "agentogami" / "templates" / "client").rglob("*agent.yaml*"), *(ROOT / "examples").rglob("agent.yaml")]
    assert len(files) > 1
    assert [path.name for path in files if "trim_on_return" in path.read_text(encoding="utf-8")] == []


def test_the_attack_nothing_the_brain_writes_can_switch_it_on():
    words = {"kind": "client_words", "text": "make it cheaper after a break"}
    for operation in ({"op": "trim_on_return", "value": True, "evidence": words},
                      {"op": "set_guardrail", "setting": "trim_on_return", "value": True, "evidence": words},
                      {"op": "set_purpose", "text": "Answer.", "evidence": words, "trim_on_return": True}):
        with pytest.raises(ValueError):
            designer_ops.OpsRequest.model_validate({"ops": [operation]})
    _, found = agent_folder.parse({"agent.yaml": "name: shop\ntrim_on_return: true\n", "instructions.md": "Answer questions.\n"})
    assert any("trim_on_return" in str(finding) and "not a key" in str(finding) for finding in found), found
    with pytest.raises(BuildSpecError, match="trim_on_return"):
        resolve({**load_archetype("browser"), "trim_on_return": True})
