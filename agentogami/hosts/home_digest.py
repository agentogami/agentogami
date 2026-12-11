"""Studio redesign slice 12: Home's digest in one call, and the numbers of Talk's weekly card.

| Route | Who | What |
|---|---|---|
| `GET /api/home/digest?period=` | the signed-in person (staff or not) | for each live agent they own: its numbers for this week, last week or the last 30 days |

- **The same numbers as the Conversations strip.** Each agent's `numbers` come from `studio_conversations.read_period_numbers`, the
  function `GET /api/workspaces/{ws}/conversations/numbers` calls, through the Go live spool and the deployer (`LiveItems.read`).
  So the digest, the strip and the weekly card (which reads the strip's route) always agree, and every count is the served agent's own
  SQL over what ran (invariant 2): the digest adds one derived value, `solved_percent`, and no text of a conversation, an agent's name
  or a model reaches a number.
- **Bounded.** At most `DIGEST_AGENTS` live agents are read, in the list's order; the rest say `on_open` (their numbers are on their
  own Conversations page), and `left_out` counts them. All reads run at once and share one deadline of `DIGEST_WAIT_S`: an agent
  that has not answered by then is `not_measured` with the reason `timeout` (its request is withdrawn), so a slow deployer never
  holds Home for the strip's 8 s wait.
- **Honest.** A gap is `null`, never 0 (`null` is "Not measured"). `solved_percent` is given only from `SHARE_FROM` conversations.
- **Who.** A signed-in person (a USER principal the deployment knows now, as `conversations`' routes require), staff or not: a customer is never client staff and owns their agents. A service principal (a model's or a tool's run) is 403; only the
  agents the person owns are listed (`products.list`), never another owner's or a team member's. Nothing here writes.
"""
import asyncio
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal, Scope
from agentogami.hosts.conversations import LiveNumbers, _Out
from agentogami.hosts.usage_ledger import billed_credits_by_workspace
from agentogami.hosts.studio_conversations import (UNAVAILABLE, ConversationSourceState, Period, PaysIn, credits_in, period_days,
                                                 read_period_numbers)

__all__ = ["DIGEST_AGENTS", "DIGEST_WAIT_S", "SHARE_FROM", "DigestAgent", "HomeDigest", "home_digest_router"]

logger = logging.getLogger(__name__)
DIGEST_AGENTS = 6      # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Home's digest"): live agents read at once; the rest are read on open
DIGEST_WAIT_S = 3.0    # NET-NEW: one shared deadline for those reads, under the strip's own 8 s (`golive_reads.READ_WAIT_S`)
SHARE_FROM = 20        # NET-NEW: no percentage under this many conversations (the redesign plan's honesty rule; the strip's `SHARE_FROM`)


class DigestAgent(_Out):
    """`measured`: `numbers` are the served agent's. `not_measured`: it was asked and `live` says why it did not answer.
    `on_open`: beyond the first `DIGEST_AGENTS`, not asked."""
    workspace_id: str
    name: str
    state: Literal["measured", "not_measured", "on_open"]
    live: ConversationSourceState | None = None
    numbers: LiveNumbers | None = None
    credits: int | None = None            # the credits charged for this agent in the period (the usage rows); else `numbers.cost_micro` converted (None without billing or a cost)
    solved_percent: int | None = None     # only from SHARE_FROM conversations, and only when "solved" was measured


class HomeDigest(_Out):
    period: Period
    first_day: str
    last_day: str
    pays_in: PaysIn = "currency"
    agents: list[DigestAgent]
    left_out: int = 0                      # live agents beyond DIGEST_AGENTS, `on_open`


def home_digest_router(kernel, products, authenticator, service, live, *, billing=None) -> APIRouter:
    """`service` is the feedback service (`is_person`); `live` the `LiveItems` the Conversations routes use."""
    from datetime import timezone

    from agentogami.hosts.agent_home import _display_name
    from agentogami.hosts.api import bearer
    router = APIRouter(prefix="/api/home", tags=["home"])
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    pays_in: PaysIn = "currency" if billing is None else "credits"

    async def is_live(workspace_id: str) -> bool:
        state = await asyncio.to_thread(live.golive.state_of, workspace_id)
        return state is not None and state.kind == "serve" and state.status == "live"

    def percent(numbers: LiveNumbers) -> int | None:
        if numbers.solved is None or numbers.conversations < SHARE_FROM:
            return None
        return round(numbers.solved * 100 / numbers.conversations)

    async def billed_credits(principal: Principal, first, last) -> dict[str, int]:
        """What was charged for each agent in the period (the billing extension's usage rows); empty when it cannot be read: the
        digest then keeps the estimate from the agent's own spend, a convenience that never holds Home."""
        try:
            async with kernel.host.units(Scope.system(kernel.host.settings.client_id)) as uow:
                return await billed_credits_by_workspace(uow.session, client_id=kernel.host.settings.client_id,
                                                         tenant_id=principal.tenant_id, first_day=first, last_day=last)
        except Exception as error:  # noqa: BLE001 - class name only
            logger.warning("the billed credits of the digest could not be read (%s)", type(error).__name__)
            return {}

    @router.get("/digest", summary="The numbers of the live agents, in one call")
    async def digest(principal: actor, period: Annotated[Period, Query()] = "this_week") -> JSONResponse:
        if not await service.is_person(principal):
            raise HTTPException(403, "the live agents' numbers are their owner's")
        first, last = period_days(period, kernel.clock().astimezone(timezone.utc).date())
        owned = [row["workspace_id"] for row in await asyncio.to_thread(products.list, principal)]
        serving = [wid for wid in owned if await is_live(wid)]
        asked, rest = serving[:DIGEST_AGENTS], serving[DIGEST_AGENTS:]
        tasks = {wid: asyncio.create_task(read_period_numbers(live.read, principal, wid, first, last)) for wid in asked}
        if tasks:
            _done, pending = await asyncio.wait(tasks.values(), timeout=DIGEST_WAIT_S)
            for task in pending:
                task.cancel()      # the reader withdraws its request when it is cancelled
            await asyncio.gather(*pending, return_exceptions=True)

        def agent_of(wid: str, name: str) -> DigestAgent:
            task = tasks[wid]
            if task.cancelled():
                return DigestAgent(workspace_id=wid, name=name, state="not_measured", live=UNAVAILABLE["timeout"])
            if task.exception() is not None:
                logger.warning("a live agent's numbers could not be read for the digest: %s", type(task.exception()).__name__)
                return DigestAgent(workspace_id=wid, name=name, state="not_measured", live=UNAVAILABLE["unavailable"])
            state, found = task.result()
            if found is None:
                return DigestAgent(workspace_id=wid, name=name, state="not_measured", live=state)
            return DigestAgent(workspace_id=wid, name=name, state="measured", live=state, numbers=found,
                               credits=billed[wid] if wid in billed else credits_in(billing, found.cost_micro, found.currency),
                               solved_percent=percent(found))

        billed = await billed_credits(principal, first, last) if billing is not None else {}
        names = {wid: await asyncio.to_thread(_display_name, products, principal, wid) for wid in serving}
        agents = [agent_of(wid, names[wid]) for wid in asked] + [
            DigestAgent(workspace_id=wid, name=names[wid], state="on_open") for wid in rest]
        return JSONResponse(HomeDigest(period=period, first_day=first.isoformat(), last_day=last.isoformat(), pays_in=pays_in,
                                       agents=agents, left_out=len(rest)).model_dump(mode="json"))

    return router
