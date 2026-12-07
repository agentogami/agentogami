"""04.98: exact callback/lookup fixture, rebinding trusted offline host ports only."""
from contextlib import contextmanager

from agentogami.capabilities.quality.fixture import EvaluationLostResponseFixture

__all__ = ["EvaluationLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: EvaluationLostResponseFixture, *, binding):
    """The offline checker's harness for a `EvaluationLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.hosts.quality_evaluation import _BoundEvaluation
    assert type(binding) is _BoundEvaluation and type(fixture.binding) is _BoundEvaluation
    assert any(cell.cell_contents is fixture.binding for cell in fixture.callback.__closure__ or ())
    assert any(cell.cell_contents is fixture.binding for cell in fixture.spec.lookup_outcome.__closure__ or ())
    prior=fixture.binding.host,fixture.binding.registry,fixture.binding.spec_ref
    for name,value in zip(('host','registry','spec_ref'),(binding.host,binding.registry,binding.spec_ref)):
        object.__setattr__(fixture.binding,name,value)
    try:
        yield
    finally:
        for name,value in zip(('host','registry','spec_ref'),prior):
            object.__setattr__(fixture.binding,name,value)
