"""RF-53: the Studio's live Inbox: what the client's live agents wait on, decided by the client's staff.

| Route (Studio) | Who | What |
|---|---|---|
| `GET /api/live-inbox` | the signed-in person (staff or not) | for each live agent they own, its staff desk (`hosts/staff_desk.py`): the writes waiting on a decision |
| `POST /api/workspaces/{ws}/live-approvals/{approval_id}` | the workspace's owner, a person | approve or deny one card |
| `POST /api/workspaces/{ws}/live-unknown/{op_id}` | the workspace's owner, a person | say whether a write nobody could confirm happened |

- **The path.** As the conversation reads (`studio_conversations.py`): the Studio holds no staff token and cannot dial the
  served agent, so both go through the Go live spool (`golive_reads.LiveReader`, `Deployer.serve_reads`): `desk` reads
  `GET /api/staff-desk`, `decide` sends one `POST /api/approvals/{id}` with the deployer's staff token.
- **Who decides.** Only this route, handling the signed-in owner's own request, writes a `decide` (invariant 1). the
  agent's owner, a person the deployment knows now, staff or not (a customer is never client staff, and the cards are
  their own agent's). Another owner's workspace, a team member's view of it included, is the same 404 as one that does not
  exist; a service principal is 403; nothing reaches the agent for either. A model, a tool or a page in the agent's
  conversation has no path here.
- **What binds.** The body is `(decision, revision, digest)`: the card's revision and the digest of the action that was
  shown. The browser never sends arguments. The served route checks both again, with the card's state and expiry;
  any of them off is 409 `conflict` (a double click included: the second finds the card decided and changes nothing). A
  card the served agent no longer holds is 404 `gone`. Only `approve` and `deny`: a session grant and "request changes"
  stay on the agent's own screens.
- **Who is recorded.** The served card's decider is the deployment's staff identity (the one `consume` re-checks). An
  approval's note names the Studio member (`Approved in the Studio by <subject>`), kept with the card and its
  `approval.decided` event; a denial's note is the model's tool result, so it names nobody ("The client's staff declined
  this."), and the member is in this host's log line only.
- **Nothing is mirrored.** The Studio keeps no copy of a card; each read asks the agent.

approval by rule, the same path and the same guards (the workspace first, then its owner, a person, then live):

| Route (Studio) | What |
|---|---|
| `GET /api/workspaces/{ws}/approval-rules` | the live agent's rules, each with today's use and its last automatic approvals |
| `POST /api/workspaces/{ws}/approval-rules` | a rule made from a card (`from_approval`); the signed-in member is its `set_by` |
| `POST /api/workspaces/{ws}/approval-rules/{rule_id}` | switch it on or off, or delete it, at the revision shown |

The rule lives in the served agent (`approval_rules`), which checks it again (its staff identity, the card it is made from, the
arguments a condition names) and is the only one to write it; the Studio keeps no copy.
"""
import asyncio
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal
from agentogami.hosts.golive_reads import LiveReader
from agentogami.hosts.golive_spool import ReadRequest, read_reply, read_request_id, utc_now
from agentogami.hosts.day_limit import DayLimit
from agentogami.hosts.staff_desk import (DeskApproval, DeskRule, DeskRuleChange, DeskRules, DeskUnknown,
                                         StaffDesk)
from agentogami.kernel.policy.approval_rules import RuleAdd, RuleDraft
from agentogami.hosts.studio_conversations import OK, UNAVAILABLE, ConversationSourceState, _REASON, _WORKSPACE

__all__ = ["LiveDecisionBody", "LiveDecision", "LiveDeskAgent", "LiveInbox", "LiveResolutionBody", "LiveRuleBody", "LiveRuleOutcome",
           "LiveRules",
           "MAX_LIVE_AGENTS", "live_inbox_router"]

logger = logging.getLogger(__name__)
MAX_LIVE_AGENTS = 20     # NET-NEW: one Inbox reply shows at most this many live agents, the ones that need a person first


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LiveDeskAgent(_Out):
    workspace_id: str
    agent_name: str
    state: ConversationSourceState
    approvals: list[DeskApproval] = Field(default_factory=list)     # as the served agent sent them
    missed: list[DeskApproval] = Field(default_factory=list)        # Its hand-offs nobody took in time
    unknown: list[DeskUnknown] = Field(default_factory=list)        # Its writes nobody could confirm; an older build sends none
    day_limit: DayLimit | None = None    # Today's stop at its day spending limit (hosts/day_limit.py); an older build sends none


class LiveInbox(_Out):
    agents: list[LiveDeskAgent]
    count: int                       # what waits on a person at every live agent (cards, unconfirmed writes), the left-out ones too
    staff: bool = True
    left_out: int = 0                # Live agents past MAX_LIVE_AGENTS, not in `agents` (those that need a person come first)


class LiveDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    decision: Literal["approve", "deny"]
    revision: int = Field(ge=0, strict=True)
    digest: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class LiveResolutionBody(BaseModel):
    """What the owner found, for the write they were shown. No note: the host names who answered."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    resolution: Literal["applied", "not_applied"]
    digest: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class LiveDecision(_Out):
    outcome: Literal["decided", "conflict", "gone", "unavailable"]
    status: str | None = None
    state: ConversationSourceState = OK


class LiveRuleBody(RuleDraft):
    """A rule the staff member sets in the Studio, from the card `from_approval`; the host names them as its setter."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    from_approval: Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")]


class LiveRules(_Out):
    state: ConversationSourceState = OK
    rules: list[DeskRule] = Field(default_factory=list)


class LiveRuleOutcome(_Out):
    outcome: Literal["set", "changed", "refused", "conflict", "gone", "unavailable"]
    code: str | None = None          # refused: the served agent's reason (`unknown_argument`, `not_eligible`, ...)
    rule: DeskRule | None = None
    state: ConversationSourceState = OK


def _note(decision: str, principal: Principal) -> str:
    """The card's note. A denial's note is the tool result the model reads (approval_resume), so it names nobody; an
    approval's note is never shown to the model and names the Studio member who approved."""
    if decision == "approve":
        return f"Approved in the Studio by {principal.subject_id}"[:500]
    return "The client's staff declined this."


def live_inbox_router(kernel, products, authenticator, service, *, golive=None, reader=None) -> APIRouter:
    """`service` is the feedback service (`is_person`, with the workspace's ownership the owner's test); `reader` the spool
    path (a test's deployer answers it)."""
    from agentogami.hosts.agent_home import _display_name
    from agentogami.hosts.api import bearer
    if golive is None:
        from agentogami.hosts.golive import golive_for
        golive = golive_for(kernel, products, authenticator)
    reader = reader or LiveReader(golive.root)
    router = APIRouter(prefix="/api", tags=["live inbox"])
    actor = Annotated[Principal, Depends(bearer(authenticator))]

    async def owner_person(principal: Principal) -> bool:
        # A person, staff or not (the reply's `LiveInbox.staff` keeps its wire name). Every route below reads or
        # decides only the person's OWN workspaces (`products.list` / `products.owned`).
        return await service.is_person(principal)

    async def live(workspace_id: str) -> bool:
        state = await asyncio.to_thread(golive.state_of, workspace_id)
        return state is not None and state.kind == "serve" and state.status == "live"

    async def ask(principal: Principal, workspace_id: str, op: str, **fields):
        request = ReadRequest(request_id=read_request_id(), client_id=principal.client_id, workspace_id=workspace_id, op=op,
                              requested_at=utc_now(), **fields)
        answer = await reader.read(request)
        if answer.reason is not None:
            return UNAVAILABLE[_REASON.get(answer.reason, "unavailable")], None
        return None, answer

    async def desk_of(principal: Principal, workspace_id: str, name: str) -> LiveDeskAgent:
        refusal, answer = await ask(principal, workspace_id, "desk")
        if refusal is not None:
            return LiveDeskAgent(workspace_id=workspace_id, agent_name=name, state=refusal)
        try:
            served = read_reply(StaffDesk, answer.body) if answer.status == 200 else None
        except ValidationError:
            served = None
        if served is None:
            return LiveDeskAgent(workspace_id=workspace_id, agent_name=name, state=UNAVAILABLE["unavailable"])
        return LiveDeskAgent(workspace_id=workspace_id, agent_name=name, state=OK,
                             approvals=served.approvals, missed=served.missed, unknown=served.unknown, day_limit=served.day_limit)

    @router.get("/live-inbox", summary="What the live agents wait on")
    async def inbox(principal: actor) -> JSONResponse:
        if not await owner_person(principal):
            return JSONResponse(LiveInbox(agents=[], count=0, staff=False).model_dump(mode="json"))
        owned = [row["workspace_id"] for row in await asyncio.to_thread(products.list, principal)]
        serving = [wid for wid in owned if await live(wid)]
        names = {wid: await asyncio.to_thread(_display_name, products, principal, wid) for wid in serving}
        agents = list(await asyncio.gather(*(desk_of(principal, wid, names[wid]) for wid in serving)))
        # Live bc1: every live agent is asked, and the ones that need a person come first (a card waiting, then a hand-off nobody
        # took, or one stopped at its day limit), so the cap on what one reply shows never hides a card; the rest keep the list's order
        # (a stable sort)
        agents.sort(key=lambda agent: 0 if agent.approvals or agent.unknown else 1 if agent.missed or agent.day_limit else 2)
        return JSONResponse(LiveInbox(agents=agents[:MAX_LIVE_AGENTS], count=sum(len(agent.approvals) + len(agent.unknown) for agent in agents),
                                      left_out=max(0, len(agents) - MAX_LIVE_AGENTS)).model_dump(mode="json"))

    async def decision_body(request: Request, workspace_id: Annotated[str, Path(pattern=_WORKSPACE)],
                            principal: actor) -> LiveDecisionBody:
        # The workspace first (the tenancy sweep): another owner's and a missing one are the same 404, before the body is
        # read, so what was sent can never tell them apart (a body the route refuses would otherwise answer 422 first).
        await asyncio.to_thread(products.owned, principal, workspace_id)
        from agentogami.hosts.feedback import _parsed
        return await _parsed(request, LiveDecisionBody)

    @router.post("/workspaces/{workspace_id}/live-approvals/{approval_id}", summary="Approve or deny one card of a live agent")
    async def decide(workspace_id: Annotated[str, Path(pattern=_WORKSPACE)],
                     approval_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")], principal: actor,
                     body: Annotated[LiveDecisionBody, Depends(decision_body)]) -> JSONResponse:
        # `decision_body` has already answered 404 for another owner's or a missing workspace, before "staff only".
        if not await owner_person(principal):
            raise HTTPException(403, "the live agents' cards are their owner's")
        if not await live(workspace_id):
            return JSONResponse(LiveDecision(outcome="unavailable", state=UNAVAILABLE["not_live"]).model_dump(mode="json"),
                                status_code=503)
        refusal, answer = await ask(principal, workspace_id, "decide", approval_id=approval_id, decision=body.decision,
                                    revision=body.revision, digest=body.digest,
                                    note=_note(body.decision, principal))
        logger.info("live card %s of %s: %s by %s, served answer %s", approval_id, workspace_id, body.decision,
                    principal.subject_id, refusal.reason if answer is None else answer.status)
        return settled(refusal, answer, "status")

    def settled(refusal, answer, said: str) -> JSONResponse:
        """The served route's answer to one decision, as the Studio's: `said` is the field of it that names what was recorded."""
        if refusal is not None:
            return JSONResponse(LiveDecision(outcome="unavailable", state=refusal).model_dump(mode="json"), status_code=503)
        if answer.status == 200:
            status = answer.body.get(said) if isinstance(answer.body, dict) else None
            return JSONResponse(LiveDecision(outcome="decided", status=status if isinstance(status, str) else None)
                                .model_dump(mode="json"))
        if answer.status == 409:
            return JSONResponse(LiveDecision(outcome="conflict").model_dump(mode="json"), status_code=409)
        return JSONResponse(LiveDecision(outcome="gone").model_dump(mode="json"), status_code=404)

    async def resolution_body(request: Request, workspace_id: Annotated[str, Path(pattern=_WORKSPACE)],
                              principal: actor) -> LiveResolutionBody:
        await asyncio.to_thread(products.owned, principal, workspace_id)     # the workspace first, as in `decision_body`
        from agentogami.hosts.feedback import _parsed
        return await _parsed(request, LiveResolutionBody)

    @router.post("/workspaces/{workspace_id}/live-unknown/{op_id}",
                 summary="Say whether a live agent's write that nobody could confirm happened")
    async def resolve(workspace_id: Annotated[str, Path(pattern=_WORKSPACE)],
                      op_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")], principal: actor,
                      body: Annotated[LiveResolutionBody, Depends(resolution_body)]) -> JSONResponse:
        """The owner's own click, with the digest of the write shown; the served agent checks it and records it (nothing is sent)."""
        if not await owner_person(principal):
            raise HTTPException(403, "the live agents' writes are their owner's")
        if not await live(workspace_id):
            return settled(UNAVAILABLE["not_live"], None, "resolution")
        refusal, answer = await ask(principal, workspace_id, "resolve", op_id=op_id, resolution=body.resolution, digest=body.digest,
                                    note=f"Recorded in the Studio by {principal.subject_id}"[:500])
        logger.info("live write %s of %s: %s by %s, served answer %s", op_id, workspace_id, body.resolution, principal.subject_id,
                    refusal.reason if answer is None else answer.status)
        return settled(refusal, answer, "resolution")

    # ---- approval rules --------------------------------------------------------------------------------------------
    async def rules_guard(principal: Principal, workspace_id: str) -> JSONResponse | None:
        await asyncio.to_thread(products.owned, principal, workspace_id)     # another owner's: the same 404 as none
        if not await owner_person(principal):
            raise HTTPException(403, "the live agents' rules are their owner's")
        if not await live(workspace_id):
            return JSONResponse(LiveRuleOutcome(outcome="unavailable", state=UNAVAILABLE["not_live"]).model_dump(mode="json"),
                                status_code=503)
        return None

    def outcome_of(refusal, answer, *, done: str) -> JSONResponse:
        if refusal is not None:
            return JSONResponse(LiveRuleOutcome(outcome="unavailable", state=refusal).model_dump(mode="json"), status_code=503)
        code = answer.body.get("code") if isinstance(answer.body, dict) else None
        if answer.status in (200, 201):
            rule = None
            try:
                rule = read_reply(DeskRule, answer.body) if done == "set" else None
            except ValidationError:
                pass
            return JSONResponse(LiveRuleOutcome(outcome=done, rule=rule).model_dump(mode="json"))
        if answer.status == 409:
            return JSONResponse(LiveRuleOutcome(outcome="conflict").model_dump(mode="json"), status_code=409)
        if answer.status == 404:
            return JSONResponse(LiveRuleOutcome(outcome="gone").model_dump(mode="json"), status_code=404)
        return JSONResponse(LiveRuleOutcome(outcome="refused", code=code if isinstance(code, str) else None)
                            .model_dump(mode="json"), status_code=422)

    @router.get("/workspaces/{workspace_id}/approval-rules", summary="The live agent's approval rules")
    async def rules(workspace_id: Annotated[str, Path(pattern=_WORKSPACE)], principal: actor) -> JSONResponse:
        closed = await rules_guard(principal, workspace_id)
        if closed is not None:
            return JSONResponse(LiveRules(state=UNAVAILABLE["not_live"]).model_dump(mode="json"), status_code=503)
        refusal, answer = await ask(principal, workspace_id, "rules")
        if refusal is not None:
            return JSONResponse(LiveRules(state=refusal).model_dump(mode="json"), status_code=503)
        try:
            served = read_reply(DeskRules, answer.body) if answer.status == 200 else None
        except ValidationError:
            served = None
        if served is None:
            return JSONResponse(LiveRules(state=UNAVAILABLE["unavailable"]).model_dump(mode="json"), status_code=503)
        return JSONResponse(LiveRules(rules=served.rules).model_dump(mode="json"))

    # The workspace first, as in `decision_body` (the tenancy sweep): another owner's and a missing one answer the same 404
    # from the ownership check before the body is read, so a body the route refuses can never tell them apart.
    async def rule_body(request: Request, workspace_id: Annotated[str, Path(pattern=_WORKSPACE)],
                        principal: actor) -> LiveRuleBody:
        await asyncio.to_thread(products.owned, principal, workspace_id)
        from agentogami.hosts.feedback import _parsed
        return await _parsed(request, LiveRuleBody)

    async def change_body(request: Request, workspace_id: Annotated[str, Path(pattern=_WORKSPACE)],
                          principal: actor) -> DeskRuleChange:
        await asyncio.to_thread(products.owned, principal, workspace_id)
        from agentogami.hosts.feedback import _parsed
        return await _parsed(request, DeskRuleChange)

    @router.post("/workspaces/{workspace_id}/approval-rules", summary="Set an approval rule from a card")
    async def add_rule(workspace_id: Annotated[str, Path(pattern=_WORKSPACE)], principal: actor,
                       body: Annotated[LiveRuleBody, Depends(rule_body)]) -> JSONResponse:
        closed = await rules_guard(principal, workspace_id)
        if closed is not None:
            return closed
        rule = RuleAdd.model_validate({**body.model_dump(mode="json"), "set_by": principal.subject_id[:200]})
        refusal, answer = await ask(principal, workspace_id, "rule_add", rule=rule)
        logger.info("live rule on %s from card %s by %s: %s", workspace_id, body.from_approval, principal.subject_id,
                    None if answer is None else answer.status)
        return outcome_of(refusal, answer, done="set")

    @router.post("/workspaces/{workspace_id}/approval-rules/{rule_id}", summary="Switch an approval rule on or off, or delete it")
    async def change_rule(workspace_id: Annotated[str, Path(pattern=_WORKSPACE)],
                          rule_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")], principal: actor,
                          body: Annotated[DeskRuleChange, Depends(change_body)]) -> JSONResponse:
        closed = await rules_guard(principal, workspace_id)
        if closed is not None:
            return closed
        refusal, answer = await ask(principal, workspace_id, "rule_change", rule_id=rule_id, rule_state=body.state,
                                    revision=body.revision)
        logger.info("live rule %s of %s: %s by %s", rule_id, workspace_id, body.state, principal.subject_id)
        return outcome_of(refusal, answer, done="changed")

    return router
