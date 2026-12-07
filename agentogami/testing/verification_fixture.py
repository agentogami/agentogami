"""04.90: native exact-callback namespace fixture, following TaskLostResponseFixture."""
from contextlib import contextmanager

from agentogami.capabilities.ver.fixture import VerificationLostResponseFixture

__all__ = ["VerificationLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: VerificationLostResponseFixture, *, units,fence):
    """The offline checker's harness for a `VerificationLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.kernel.state.namespaces import NamespaceStore
    from agentogami.hosts.verification import _VerificationStore, _VerificationFence
    assert type(fixture.store) is _VerificationStore
    assert type(fence) is _VerificationFence
    namespace = fixture.store._namespace
    assert type(namespace) is NamespaceStore and namespace._capability == 'ver'
    assert fixture.spec.name == 'verify_task'
    assert any(cell.cell_contents is fixture.store for cell in fixture.callback.__closure__ or ()), 'verification fixture callback differs'
    previous = namespace._units,namespace._fence,fixture.store._service,fixture.store._fence
    object.__setattr__(namespace,'_units',units)
    object.__setattr__(namespace,'_fence',fence)
    object.__setattr__(fixture.store,'_service',fence._service)
    object.__setattr__(fixture.store,'_fence',fence)
    try:
        yield
    finally:
        object.__setattr__(namespace,'_units',previous[0])
        object.__setattr__(namespace,'_fence',previous[1])
        object.__setattr__(fixture.store,'_service',previous[2])
        object.__setattr__(fixture.store,'_fence',previous[3])
