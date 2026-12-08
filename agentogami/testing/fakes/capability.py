"""The fake capability: a descriptor for the catalog tests (work item 04.01; spec 04 README R1, R2 and the Catalog
row of "Contracts"). It is not in the shipped catalog (`agentogami/capabilities/catalog.py` is empty in stage 2);
a test hands the loader a map of its own that points here ('s rule of owning the fake, spec 00 section 4).

- `FakeDescriptor(id)` is a `CapabilityDescriptor` (`agentogami.contracts`) that assembles nothing: `build` records
  its id in `BUILT` and returns empty `CapabilityParts`.
- `agentogami.testing.fakes.capability_alpha` and `capability_beta` each hold one, named `descriptor`, with the ids
  `fake-alpha` and `fake-beta`. Each records its own import in `IMPORTED` when its module body runs, which stands
  for what a real capability's module would do at import (read a secret, open a connection, build a client): a
  test reads `IMPORTED` and `sys.modules` to see which capability modules the loader imported, and `BUILT` to
  see that nothing was built.

The lists belong to this module and a test empties them. They are not thread-safe and are not a record of
anything but a test's own load.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from agentogami.contracts import BuildContext, CapabilityParts

__all__ = ["BUILT", "IMPORTED", "FakeConfig", "FakeDescriptor"]

IMPORTED: list[str] = []
"""The names of the fake capability modules whose body has run, in order."""

BUILT: list[str] = []
"""The ids of the fake descriptors whose `build` has run, in order."""


class FakeConfig(BaseModel):
    """The fake's `config_model`: it takes no setting."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class FakeDescriptor:
    """A `CapabilityDescriptor` that provides and requires nothing (unless asked) and builds nothing."""

    version = "1.0.0"
    kernel_compat = ">=0"
    config_model = FakeConfig

    def __init__(
        self, capability_id: str, *, provides: frozenset[str] = frozenset(), requires: frozenset[str] = frozenset()
    ) -> None:
        self.id = capability_id
        self.provides = provides
        self.requires = requires

    def build(self, ctx: BuildContext) -> CapabilityParts:
        BUILT.append(self.id)
        return CapabilityParts()
