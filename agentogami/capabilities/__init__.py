"""Capabilities: the static catalog and, from 04.10, the capabilities it lists (work item 04.01; spec 04
README "Rules every capability follows" R1-R11 and "Contracts"; design section 1 row 20 L90, section 2
L147-166, section 4.4 L329, section 4.5 L352, section 5 L491-494).

- `catalog.py` (04.01): `CATALOG`, a literal, read-only map of capability id to `"module:Descriptor"`. Stage 2
  ships no capability, so it is empty. It imports nothing.
- `<id>/descriptor.py` (from 04.10): the capability's `CapabilityDescriptor` (`agentogami.contracts`). It imports
  the contracts and no SDK capability code: neither `pydantic_ai_harness` nor `pydantic_ai.capabilities`.
- `<id>/adapter.py` (from 04.10): the only file that may import `pydantic_ai_harness`.

Nothing in the kernel or in `agentogami.contracts` imports this package (`.importlinter`, work item 04.01): the
host passes `CATALOG` to compose, which imports one entry by its module string when a spec enables its id
(`agentogami.kernel.compose.capabilities`). A capability that is not enabled is never imported.
"""
