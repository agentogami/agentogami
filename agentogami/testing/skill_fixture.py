"""04.24: retain the exact checked callback and rebind only trusted host ports."""
from contextlib import contextmanager

from agentogami.capabilities.skills.fixture import SkillLostResponseFixture

__all__ = ["SkillLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: SkillLostResponseFixture, *, binding):
    """The offline checker's harness for a `SkillLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.hosts.skills import _BoundSkills, SkillHost
    assert type(fixture.binding) is _BoundSkills and type(binding) is _BoundSkills
    assert type(binding.host) is SkillHost and fixture.spec.name == 'propose_skill'
    assert any(cell.cell_contents is fixture.binding for cell in fixture.callback.__closure__ or ())
    names = ('host', 'registry', 'spec_ref', 'idempotency_window_s')
    old = tuple(getattr(fixture.binding, name) for name in names)
    for name in names:
        object.__setattr__(fixture.binding, name, getattr(binding, name))
    try:
        yield
    finally:
        for name, value in zip(names, old):
            object.__setattr__(fixture.binding, name, value)
