"""The second fake capability module (work item 04.01): `descriptor` is the `FakeDescriptor` of `fake-beta`. A
test enables the first and leaves this one out, to see that a disabled capability's module is not imported.
Importing this module records its name in `agentogami.testing.fakes.capability.IMPORTED`."""

from __future__ import annotations

from agentogami.testing.fakes.capability import IMPORTED, FakeDescriptor

IMPORTED.append(__name__)

descriptor = FakeDescriptor("fake-beta")
