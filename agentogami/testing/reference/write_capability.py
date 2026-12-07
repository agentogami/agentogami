"""03.14 uses the same writes through both capability fixture contribution paths."""
from agentogami.contracts import CapabilityParts
from agentogami.testing.fakes.capability import FakeDescriptor
from agentogami.testing.reference import writes


class ReferenceWrites(FakeDescriptor):
    def build(self, ctx):
        # One fixture arrives with its native binding; another belongs to the
        # capability's parts (also the registration path for toolset/MCP writes).
        return CapabilityParts(tools=(writes.idempotent,
            writes.reconcilable.model_copy(update={"fixtures": ()}), writes.unsafe),
            fixtures=writes.reconcilable.fixtures)


descriptor = ReferenceWrites("reference-writes")
