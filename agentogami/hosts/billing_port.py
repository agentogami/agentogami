"""The seam between the engine and a platform's billing: what the host asks of the one optional billing object.

Billing is optional and the engine never depends on how it is done. A host either has no billing (a self-hosted install, dev, every
test that does not ask for it) or exactly ONE billing object, built at start (`__main__.serve`) by the installed billing provider:
a host plugin whose module defines `billing_for` (`hosts/services.billing_provider`), or the engine's built-in module while it still
ships one. The object is then reachable three ways, all the same object: `kernel._billing` (set by its `attach`), the `billing`
argument of `create_app` and the routers it is handed to, and `app.state.billing` (set by whoever mounts its routes).

Engine code only ever calls the members of `BillingPort` on it, after checking that it is not `None`; with no billing every one of
those call sites behaves as if nothing were configured. No engine module outside the billing provider imports the provider's
modules or its library. The answers a provider raises for "payment needed" have one shape: `kernel.budget.hooks.StartRefused`
for a new run (HTTP `status` with `{"detail": {"code", "message", ...}}`), and an `HTTPException(402, detail={"code", "message",
"upgrade_url"})` for a plan gate; Studio opens its payment dialog on the codes it knows.

What a provider registers besides the object: the brake's settlement observer and start gate (`kernel/budget/hooks.py`), and the
team-join rule (`hosts/team_join.py`), both in its `attach`.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Protocol, runtime_checkable

__all__ = ["ACCOUNT_PREFIX", "BillingPort", "account_of", "tenant_of"]

ACCOUNT_PREFIX = "acct:"


def account_of(tenant_id: str) -> str:
    """The billing account id of a tenant: one account per tenant."""
    return ACCOUNT_PREFIX + tenant_id


def tenant_of(account_id: str) -> str | None:
    """The tenant a billing account id names, or `None` for an id this host did not make."""
    return account_id[len(ACCOUNT_PREFIX):] if account_id.startswith(ACCOUNT_PREFIX) and len(account_id) > len(ACCOUNT_PREFIX) else None


@runtime_checkable
class BillingPort(Protocol):
    """The members of the billing object that engine code uses (the module docstring). A provider's object has at least these."""

    service: Any
    """The billing library's service. Read for a plan's `features` (`tenant_providers.plan_byok_allowance`) and to charge a hosted
    run's overage (`byok_runtime.ByokRunGate`)."""

    def attach(self) -> None:
        """Set the brake's hooks and the team-join rule on the kernel, and `kernel._billing` to this object."""

    async def run(self, stop: asyncio.Event) -> None:
        """The provider's background work while the host serves, until `stop`."""

    async def close(self) -> int:
        """Wait (bounded) for work in flight as the host stops."""

    async def comped(self, tenant_id: str) -> bool:
        """Whether the account is never gated or charged."""

    async def subscribed(self, tenant_id: str) -> bool:
        """Whether the account pays right now."""

    async def plans_of(self, tenant_ids: Iterable[str]) -> dict[str, str]:
        """The plan key each account is on now (shown as it is, never interpreted by the engine)."""

    async def require_live_slot(self, principal: Any, live_now: int) -> None:
        """Raise the 402 answer when the person may not put one more agent live."""

    async def require_developer_api(self, principal: Any) -> None:
        """Raise the 402 answer when the person may not make a developer key."""

    def credits_of_cost(self, actual: int, currency: str | None) -> int | None:
        """A recorded cost in the units the person pays, or `None`."""

    def estimate_credits(self, model: str, input_tokens: int, output_tokens: int) -> int:
        """What one call would cost in the units the person pays."""

    def owner_pause(self, owners: Callable[[str], Awaitable[str | None]], *, clock: Callable[[], float] | None = None) -> Any:
        """The public agent door's pause check: an object whose `async reason(workspace_id)` is `None` (served) or the 402 code,
        and whose `billing` is this object. `owners` maps a workspace to its owner's tenant (`hosts/workspace_owner.owner_lookup`)."""
