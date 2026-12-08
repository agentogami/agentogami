"""04.65 native fixture preludes are real governed reads, never setup effects."""
from dataclasses import fields, replace
from types import SimpleNamespace

import pytest

from agentogami.testing.lost_response import ToolLostResponseFixture


def test_native_memory_fixture_can_declare_real_read_prelude():
    assert "prelude" in {field.name for field in fields(ToolLostResponseFixture)}, (
        "native edit fixtures need a real read prelude before the checked write")


def test_native_memory_fixture_human_origin_requires_explicit_user_actor():
    assert "authenticated_human" in {field.name for field in fields(ToolLostResponseFixture)}, (
        "memory proof needs an explicit trusted authenticated human fixture")
    from agentogami.testing.reference.writes import idempotent
    for value in ("yes", 1):
        with pytest.raises(ValueError, match="authenticated_human requires"):
            replace(idempotent.fixtures[0], authenticated_human=value)
    for kind in ("trigger", "agent"):
        with pytest.raises(ValueError, match="authenticated_human requires"):
            replace(idempotent.fixtures[0], authenticated_human=True,
                principal=idempotent.fixtures[0].principal.model_copy(update={"kind": kind}))


@pytest.mark.parametrize("name", ["records.write_idempotent", "missing"])
def test_native_memory_fixture_prelude_refuses_write_or_unknown_tool(name):
    from agentogami.testing.lost_response import _checked_prelude
    from agentogami.testing.reference.writes import idempotent
    fixture = replace(idempotent.fixtures[0], prelude=((name, {}),))
    composition = SimpleNamespace(bindings=(idempotent.spec,))
    with pytest.raises(AssertionError, match="prelude requires declared READ"):
        _checked_prelude(composition, fixture)
