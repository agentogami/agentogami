"""Explicit trusted host injection; a capability never discovers OS roots."""
from typing import Protocol

from agentogami.contracts import RunIdentity


class MemoryHostPort(Protocol):
    async def can_write(self, identity: RunIdentity) -> bool: ...

    def owns(self, bound: object) -> bool: ...
