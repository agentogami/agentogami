"""04.80: exact native schedule callback binding, using namespace F3 mechanics."""

# with changes: the three schedule tools and their cap_trg namespace.
from contextlib import contextmanager

from agentogami.capabilities.trg.fixture import ScheduleLostResponseFixture

__all__ = ["ScheduleLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: ScheduleLostResponseFixture, *, units, fence):
    """The offline checker's harness for a `ScheduleLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.kernel.state.namespaces import NamespaceStore
    assert type(fixture.store) is NamespaceStore and fixture.store._capability == 'trg'
    assert fixture.spec.name in {'create_schedule', 'pause_schedule', 'cancel_schedule'}
    assert any(cell.cell_contents is fixture.store for cell in fixture.callback.__closure__ or ())
    previous = fixture.store._units, fixture.store._fence
    object.__setattr__(fixture.store, '_units', units)
    object.__setattr__(fixture.store, '_fence', fence)
    try:
        yield
    finally:
        object.__setattr__(fixture.store, '_units', previous[0])
        object.__setattr__(fixture.store, '_fence', previous[1])
