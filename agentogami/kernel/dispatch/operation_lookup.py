"""Scoped read-only operation lookup (03.02; spec 03 section 4.1).

Compose injects this implementation behind the SDK/driver-free ReplayLookup port. Like
FencedAudit and ArtifactSpill, this module is not imported by the dispatch package:
agentogami.api's client-facing import path must not load SQLAlchemy.
"""

from __future__ import annotations

from dataclasses import dataclass

from agentogami.contracts import Operation, Scope
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.repositories import OperationRepository



# MCPApprovalRepository.get_any (L82-96), with changes: the existing state repository
# enforces both client and tenant, and the lookup names the logical run/tool-call key.
# The injected implementation follows dispatch/audit_unit.py:FencedAudit's import seam.
@dataclass(frozen=True)
class ScopedOperationLookup:
    """Reads through one existing scoped unit; it creates no operation or approval."""

    units: SqlUnitOfWorkFactory

    async def lookup(self, scope: Scope, call_key: tuple[str, str]) -> Operation | None:
        async with self.units(scope) as uow:
            return await OperationRepository(uow.session, uow.scope).by_call(*call_key)
