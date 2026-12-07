"""03.14 development API: C5 common checks cannot discard opaque fixture declarations."""

from compose_harness import DEV_YAML
from test_capability_assembly import _spec, _tool_spec
from agentogami.contracts import CapabilityParts, ToolBinding
from agentogami.kernel.compose import load_deploy
from agentogami.kernel.compose.parts import _checked_parts


def test_checked_contribution_keeps_opaque_fixture_and_callback_identity():
    part_fixture, tool_fixture = object(), object()

    async def body(action, context):
        raise AssertionError("checking fixture declarations must not invoke a tool")

    proposed = CapabilityParts(tools=(ToolBinding(spec=_tool_spec(), fn=body,
                                                 fixtures=(tool_fixture,)),),
                               fixtures=(part_fixture,))
    checked = _checked_parts(proposed, spec=_spec("alpha"), deploy=load_deploy(DEV_YAML))
    assert len(checked.fixtures) == 1 and checked.fixtures[0] is part_fixture
    [binding] = checked.tools
    assert binding.fn is body
    assert len(binding.fixtures) == 1 and binding.fixtures[0] is tool_fixture, (
        "common contribution reconstruction discarded the registered tool fixture")
