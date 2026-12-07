"""The shared SDK-free client context (03.02; design sections 5 and 12.2).

Preparation and native bodies receive only client deps, never the kernel's run identity,
scope, tally, stop signal, state ports or the SDK's RunContext.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from agentogami.contracts import RunDeps, RunIdentity


@dataclass(frozen=True)
class _ClientDepsBinding:
    """Explicit trusted host adapter; ordinary callable deps retain their meaning.

    The immutable identity is supplied only by authenticated dispatch/SDK deps.
    A platform adapter checks destination ownership on every invocation. Its
    filesystem/lock reads run off the event loop (03.26).
    """

    bind: Callable[[RunIdentity], Any]
    # Explicit private host options, never inferred from ordinary callable deps.
    _bind_async: Callable[[RunIdentity], Awaitable[Any]] | None = None
    _for_host: Callable[[Any], _ClientDepsBinding] | None = None
    # 04.66: trusted host data uses the existing layer-7 volatile port.
    _volatile: Callable[[RunIdentity, tuple], Awaitable[str | None]] | None = None


async def bind_client_deps(deps: Any, identity: RunIdentity | None) -> Any:
    if isinstance(deps, _ClientDepsBinding):
        if not isinstance(identity, RunIdentity):
            raise TypeError("client services need an authenticated RunIdentity")
        if deps._bind_async is None:
            deps = await asyncio.to_thread(deps.bind, identity)
        else:
            deps = await deps._bind_async(identity)
    if isinstance(deps, RunDeps):
        raise TypeError("RunDeps are the kernel's, never a tool's client deps")
    return deps


@dataclass(frozen=True)
class ClientToolContext:
    """The existing native ToolContext shared with preparation; client deps retain their own type."""

    deps: Any

    def __post_init__(self) -> None:
        if isinstance(self.deps, RunDeps):
            raise TypeError("RunDeps are the kernel's, never a tool's client deps")
