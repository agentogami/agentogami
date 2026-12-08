"""04.54: exact PR callback fixture; only the offline checker rebinds host ports."""
from contextlib import contextmanager

from agentogami.capabilities.exec.fixture import PrLostResponseFixture

__all__ = ["PrLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: PrLostResponseFixture, *, binding):
    """The offline checker's harness for a `PrLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.hosts.pr import _BoundPr, PrService
    assert type(fixture.binding) is _BoundPr and type(binding) is _BoundPr
    assert type(binding.service) is PrService
    assert fixture.spec.name == 'open_pr'
    assert any(cell.cell_contents is fixture.binding for cell in fixture.callback.__closure__ or ()), 'PR fixture callback differs'
    previous = fixture.binding.service, fixture.binding.registry, fixture.binding.spec_ref
    object.__setattr__(fixture.binding, 'service', binding.service)
    object.__setattr__(fixture.binding, 'registry', binding.registry)
    object.__setattr__(fixture.binding, 'spec_ref', binding.spec_ref)
    try:
        yield
    finally:
        for name, value in zip(('service', 'registry', 'spec_ref'), previous):
            object.__setattr__(fixture.binding, name, value)
