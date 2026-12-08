"""04.95: exact native callback fixture; host ports alone are rebound offline."""
from contextlib import contextmanager

from agentogami.capabilities.quality.fixture import QualityLostResponseFixture

__all__ = ["QualityLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: QualityLostResponseFixture, *, store=None,binding=None):
    """The offline checker's harness for a `QualityLostResponseFixture` (moved here from the declaration, review F4)."""
    if fixture.spec.name in {'approve_scaffold_tool','edit_candidate'}:
        from agentogami.hosts.quality import _BoundQuality
        if fixture.spec.name=='edit_candidate' and binding is None:
            from agentogami.hosts.quality import _QualityStore
            assert type(store) is _QualityStore
            binding=store.binding
        assert type(fixture.service) is _BoundQuality and type(binding) is _BoundQuality
        assert any(cell.cell_contents is fixture.service for cell in fixture.callback.__closure__ or ())
        names = ('host','registry','spec_ref')
        old = tuple(getattr(fixture.service,name) for name in names)
        for name in names:
            object.__setattr__(fixture.service,name,getattr(binding,name))
        try:
            yield
        finally:
            for name,value in zip(names,old):
                object.__setattr__(fixture.service,name,value)
        return
    from agentogami.hosts.quality import _QualityStore
    assert type(store) is _QualityStore
    assert any(cell.cell_contents is fixture.service for cell in fixture.callback.__closure__ or ())
    old = fixture.service._store
    fixture.service._store = store
    try:
        yield
    finally:
        fixture.service._store = old
