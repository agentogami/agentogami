"""A2's real capability descriptor (04.03), returning the reference READ as a toolset.

It uses the same reviewed tool declaration/body, census desk and production assembly
as the native reference case. It has no source-discovery or production catalog entry.
"""

from pydantic_ai.toolsets import FunctionToolset

from agentogami.contracts import BuildContext, CapabilityParts, ToolsetBinding
from agentogami.kernel.dispatch import sdk_tool
from agentogami.testing.fakes.capability import FakeDescriptor
from agentogami.testing.reference.client.orders import look_up_order


class ReferenceRead(FakeDescriptor):
    def build(self, ctx: BuildContext) -> CapabilityParts:
        return CapabilityParts(toolsets=(ToolsetBinding(
            toolset=FunctionToolset([sdk_tool(look_up_order)]), specs=(look_up_order.spec,),
        ),))


descriptor = ReferenceRead("reference-read")
