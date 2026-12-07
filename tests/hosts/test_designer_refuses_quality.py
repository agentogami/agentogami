"""Second review of p13, finding 1: the designer could give a built agent the quality capability, with
`carry_unchanged_for_build: true` among its settings. No built agent needs quality (it is the platform's self-test authoring, the
brain's own), so the designer refuses it whole, with a plain reason: on the op path (apply_ops), for a stored draft that already
holds it, and in the host's validator the designer's destination runs on every draft."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.brain_designer_tools import designer_hooks
from agentogami.hosts.client import load_client
from brain import designer_ops as ops
from tests.hosts.test_brain_designer_ops import batch, real_rules, said

BRAIN = Path(__file__).resolve().parents[2] / "clients" / "brain"
CARRY = {"idempotency_window_s": 600.0, "carry_unchanged_for_build": True}


@pytest.mark.parametrize("config", [CARRY, {"idempotency_window_s": 600.0}])
def test_the_designer_op_path_refuses_the_quality_capability_with_or_without_the_carry(config):
    base_spec, defaults, validate = real_rules()
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base_spec, batch({"op": "add_capability", "capability": "quality", "config": config, "evidence": said()}),
                         defaults=defaults, validate=validate)
    message = refused.value.findings[0]["message"]
    assert "quality is the platform's own self-test" in message, message


def test_a_stored_draft_that_already_holds_quality_is_refused_on_its_next_batch():
    base_spec, defaults, validate = real_rules()
    raw = base_spec.model_dump(mode="json")
    raw["capabilities"] = {**raw["capabilities"], "quality": CARRY}
    held = AgentSpec.model_validate(raw)
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(held, batch({"op": "record_setting", "setting": "name", "value": "Cafe helper", "evidence": said()}),
                         defaults=defaults, validate=validate)
    assert any("quality is the platform's own self-test" in item["message"] for item in refused.value.findings)


def test_the_hosts_validator_refuses_a_draft_with_quality_before_anything_else():
    client = load_client(BRAIN, "dev")
    _, validate, _ = designer_hooks(SimpleNamespace(routes=object(), client=client))   # the routes are never reached
    base_spec, _, _ = real_rules()
    raw = base_spec.model_dump(mode="json")
    raw["capabilities"] = {**raw["capabilities"], "quality": CARRY}
    found = validate(AgentSpec.model_validate(raw))
    assert [item["rule"] for item in found] == ["designer"] and "quality" in found[0]["where"], found
