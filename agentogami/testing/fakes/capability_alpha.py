"""The first fake capability module (work item 04.01): `descriptor` is the `FakeDescriptor` of `fake-alpha`.
Importing this module records its name in `agentogami.testing.fakes.capability.IMPORTED`, which stands for the code
a real capability runs at import. See that module."""

from __future__ import annotations

from agentogami.testing.fakes.capability import IMPORTED, FakeDescriptor

IMPORTED.append(__name__)

descriptor = FakeDescriptor("fake-alpha")
