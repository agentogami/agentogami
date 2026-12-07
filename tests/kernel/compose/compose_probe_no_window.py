"""validation fixture: idempotency without declared retention is unsafe."""
from compose_probe_write import write_probe
from agentogami.contracts import EffectClass

no_window = write_probe.model_copy(update={"spec": write_probe.spec.model_copy(update={
    "name": "probe.no_window", "effect": EffectClass.WRITE_IDEMPOTENT})})
# Imported bindings must not also be exposed as tools by this fixture.
del write_probe
