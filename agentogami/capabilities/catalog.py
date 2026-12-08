"""The capability catalog (work item 04.01; spec 04 README R1, R2 and "Contracts", the Catalog row; design
section 1 row 20 L90, section 2 L147-166, section 5 L491-494).

`CATALOG` maps a capability id to where its descriptor lives, as `"module:Name"`: the module is
`agentogami.capabilities.<id>.descriptor` and `Name` is the attribute that holds the `CapabilityDescriptor`
(`agentogami.contracts`). It is a literal behind a read-only wrapper, so reading it imports no capability.
Each v1 capability adds one line when its item lands (04.10 onward).

It is static on purpose: no discovery, no entry points, no plugin folder, no hot reload (design section 1 row 20,
section 2 L159). A capability is added to the catalog by a release, never by a client. Compose imports an entry
only when a spec's `capabilities:` enables its id (`agentogami.kernel.compose.capabilities`), and the host gives
compose this map, because the kernel never imports `agentogami.capabilities` (`.importlinter`).

This file imports only the standard library's typing helpers, and `tests/capabilities/test_catalog.py` reads its
syntax tree to prove it holds a literal and nothing else.

Pattern from hermes-agent@0a374d167 gateway/run.py:_BUILTIN_ADAPTERS (L3338-3356: a literal table from a
platform to the module and the class names of its adapter, imported only for a platform that is configured), with
changes: the key is a capability id, the value one `"module:Name"` string, and there is no requirements probe
or warning: `requires`, `kernel_compat` and the config are checked by `compose.validate`, and an unmet one stops
composition (R10), where Hermes warns and skips the platform.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

__all__ = ["CATALOG"]

CATALOG: Final[Mapping[str, str]] = MappingProxyType({
    "deep_search": "agentogami.capabilities.deep_search.descriptor:descriptor",
    "delegation": "agentogami.capabilities.delegation.descriptor:descriptor",
    "trg": "agentogami.capabilities.trg.descriptor:descriptor",
    "tasks": "agentogami.capabilities.tasks.descriptor:descriptor",
    "exec": "agentogami.capabilities.exec.descriptor:descriptor",
    "ver": "agentogami.capabilities.ver.descriptor:descriptor",
    "quality": "agentogami.capabilities.quality.descriptor:descriptor",
    "retrieval": "agentogami.capabilities.retrieval.descriptor:descriptor",
    "knowledge": "agentogami.capabilities.knowledge.descriptor:descriptor",
    "web": "agentogami.capabilities.web.descriptor:descriptor",
    "memory": "agentogami.capabilities.memory.descriptor:descriptor",
    "woocommerce": "agentogami.capabilities.woocommerce.descriptor:descriptor",
    "code_sandbox": "agentogami.capabilities.code_sandbox.descriptor:descriptor",
    "email": "agentogami.capabilities.email.descriptor:descriptor",
    "handoff": "agentogami.capabilities.handoff.descriptor:descriptor",
})
