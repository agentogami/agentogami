"""A destination's retention is declared, never guessed."""
import pytest
from pydantic import ValidationError

import compose_probe_write
from agentogami.contracts import EffectClass
from agentogami.kernel.compose import validate
from test_validate import _spec, _deploy, _raw_spec, _raw_deploy


@pytest.mark.parametrize("window", [None, 60.0])
def test_idempotent_composition_requires_declared_retention(monkeypatch, window):
    binding = compose_probe_write.write_probe
    monkeypatch.setattr(compose_probe_write, "write_probe", binding.model_copy(update={
        "spec": binding.spec.model_copy(update={"effect": EffectClass.WRITE_IDEMPOTENT,
                                               "idempotency_window_s": window})}))
    raw = _raw_spec()
    raw["profile"] = "act"
    raw["tools"] = {"modules": ["compose_probe_write"]}
    report = validate(_spec(raw), _deploy(_raw_deploy("dev")))
    assert bool([r for r in report.refusals if r.rule == "idempotency-window"]) == (window is None)


@pytest.mark.parametrize("window", [0.0, -1.0, float("inf"), float("nan"), True])
def test_idempotency_window_rejects_nonpositive_nonfinite_and_boolean(window):
    data = dict(compose_probe_write.write_probe.spec)
    with pytest.raises(ValidationError):
        type(compose_probe_write.write_probe.spec)(**{**data, "idempotency_window_s": window})
