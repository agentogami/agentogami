"""RF-53: a served agent's staff desk, the one read the Studio's live Inbox asks the deployer for.

| Route (served agent) | Who | What |
|---|---|---|
| `GET /api/staff-desk` | the deployment's staff token | the writes waiting on a person's decision, each with its conversation |

- **What it lists.** The approvals the caller may decide now (`ApprovalDecisions.list_pending`, the same eligibility the
  decision route checks again), each with the exact action (tool, description, canonical arguments, resource), the
  `digest` of that action, its `revision` and when it expires, plus the conversation it came from: the opaque handle the
  conversation reads use (`hosts/conversations.py`; None for a session that is no public channel's) and the visitor's
  question that started the run. A hand-off (the `handoff` capability) is the same card, marked `kind: handoff`.
- **How to reach the visitor.** A hand-off card carries `reach`: the email address or phone number the visitor typed
  into the page's form (`hosts/handoff_contacts.py`), the client's own signed user id of a signed visitor, or `none`. A hand-off
  nobody took in time is listed under `missed` (at most `MAX_MISSED`, for `MISSED_DAYS`), with its contact; nothing decides it.
  One nobody can follow up (no contact left, or it was erased with the person) keeps nothing of the visitor there: no
  question, summary or conversation, only that a hand-off was missed and why it was asked for. nor does any card, waiting
  or missed, whose visitor an end user's erasure removed (`handoff_erasures`), a signed visitor's included.
- **What it never says.** No raw identity: `requested_by` (the visitor's subject) is left out (a hand-off's signed id above
  is the one exception: reaching the customer is the point of a hand-off). Text is redacted as the
  Activity tab redacts it (`admin_redact`), the question is cut to `QUESTION_CHARS`. `asked` adds the visitor's last messages
  of the same conversation: the one that started the run is often only the answer to the agent's own question. Shown, never bound.
- **Deciding** stays the host's one route, `POST /api/approvals/{id}`, with the `digest` shown: the desk writes
  nothing. A model, a tool or the desk itself cannot decide.
- **Who may read.** As the conversation reads: the staff token only; a visitor's token is 403 before it is looked up, a
  token that is not `client_staff` is 403, no token is 401.

approval by rule, the same staff token only:

| Route (served agent) | What |
|---|---|
| `GET /api/staff-desk/rules` | the rules, each with today's use against its limits and its last automatic approvals |
| `POST /api/staff-desk/rules` | a new rule made from a card (`from_approval`): its tool and version are that card's operation's |
| `POST /api/staff-desk/rules/{rule_id}` | switch it `on` or `off`, or `deleted`, at the revision shown (another one: 409) |

`set_by` is the Studio member the Studio's route names (as a decision's note does); the rule's writer is this
deployment's staff identity, whose current authority admission re-checks for every call the rule approves. No model, tool,
page or import reaches these routes: they take the staff token only, and the Studio's route is the one that sends them.
"""
import secrets
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import select, true
from starlette.exceptions import HTTPException

from agentogami.capabilities.handoff.descriptor import HANDOFF_TOOL
from agentogami.contracts import Conflict, EffectClass, NotFound, OperationResolution, Principal, PrincipalKind
from agentogami.hosts.admin_projection import admin_redact
from agentogami.hosts.day_limit import DayLimit, day_limit_today
from agentogami.hosts.conversations import SCHEDULE_PREFIX, SERVED_PREFIXES, WEBHOOK_PREFIX, _root_key, handle_of, keys_of
from agentogami.hosts.delivery_widget import SESSION_PREFIX, USER_PREFIX
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.approval_rules import RuleAdd, RuleCondition, RuleDraft
from agentogami.kernel.policy.decisions import MAX_APPROVAL_PAGE
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["DeskApproval", "DeskReach", "MAX_MISSED", "MISSED_DAYS", "DeskRule", "DeskRuleChange", "DeskRuleUse", "DeskRules", "DeskResolution", "DeskUnknown",
           "MAX_UNKNOWN", "StaffDesk", "QUESTION_CHARS",
           "staff_desk_router"]

# PROPOSED (docs/REFERENCE-PARAMETERS.md, "Hand-off contact"): a hand-off nobody took stays on the desk as "not picked up" for
# a week, the longest a weekend plus a holiday keeps a team away, and at most 50 of them (one desk read)
MISSED_DAYS = 7
MAX_MISSED = 50
# PROPOSED (docs/REFERENCE-PARAMETERS.md): the writes whose outcome is unknown in one desk read, the oldest first
MAX_UNKNOWN = 50
QUESTION_CHARS = 600     # NET-NEW: the same cut as a kept live exchange (studio_conversations, `feedback.origin`)
# NET-NEW (docs/REFERENCE-PARAMETERS.md): how much of the visitor's side a card shows
ASKED_MESSAGES = 5
ASKED_CHARS = 1500


def last_asked(messages: list[str]) -> list[str]:
    """The visitor's last messages (oldest first, as given) for a card: redacted, each cut as the question is, at most
    `ASKED_MESSAGES` and `ASKED_CHARS` together; the oldest are left out first, the newest never."""
    kept, chars = [], 0
    for message in reversed([admin_redact(said)[:QUESTION_CHARS] for said in messages if said and said.strip()][-ASKED_MESSAGES:]):
        chars += len(message)
        if kept and chars > ASKED_CHARS:
            break
        kept.insert(0, message)
    return kept


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DeskReach(_Out):
    """How staff can reach the visitor of a hand-off. `email` or `phone`: what the visitor typed into the page's
    form (`value`, and `name` if they gave one); `signed`: the client's signed identity (`value` is the client's own user id);
    `none`: no way to reach the visitor."""
    kind: Literal["email", "phone", "signed", "none"]
    value: str | None = None
    name: str | None = None


class DeskApproval(_Out):
    kind: Literal["write", "handoff"] = "write"     # handoff: the agent's `hand_off_to_person` card: take or close it
    approval_id: str
    run_id: str
    conversation: str | None = None     # the conversation's handle (`cv_...`), None for a session of no public channel
    channel: str | None = None          # `widget` or `api`, as the conversation reads name it
    question: str = ""                  # the message that started the run, redacted and cut
    asked: list[str] = Field(default_factory=list)   # the visitor's last messages up to that one, oldest first (`last_asked`)
    tool: str
    description: str
    args: dict[str, Any]
    resource_key: str | None = None
    digest: str
    revision: int
    expires_at: str
    reach: DeskReach | None = None      # A hand-off's way to reach the visitor (None for a write)


class DeskUnknown(_Out):
    """A write that was sent and whose outcome nobody knows. Its run stopped, it is never sent again, and its tool sends nothing for
    any visitor until the team says what happened (`POST /api/staff-desk/unknown/{op_id}`)."""
    op_id: str
    run_id: str                         # the turn it stopped (the root run)
    conversation: str | None = None
    channel: str | None = None
    question: str = ""
    asked: list[str] = Field(default_factory=list)
    tool: str
    description: str
    args: dict[str, Any]
    digest: str
    since: str


class DeskResolution(BaseModel):
    """What a person of the team found: the write happened, or it did not; bound to the digest of the write they were shown."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    resolution: Literal["applied", "not_applied"]
    digest: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
    note: Annotated[str, StringConstraints(max_length=500)] | None = None


class StaffDesk(_Out):
    approvals: list[DeskApproval]
    missed: list[DeskApproval] = Field(default_factory=list)   # Hand-offs nobody took in time, newest first
    unknown: list[DeskUnknown] = Field(default_factory=list)   # Writes nobody could confirm, the oldest first
    day_limit: DayLimit | None = None    # Today's stop at the agent's day spending limit (hosts/day_limit.py); None: none today


class DeskRuleUse(_Out):
    """One automatic approval of a rule: when, the card's id, the exact arguments, and what the write did."""
    approval_id: str
    decided_at: str
    args: dict[str, Any]
    status: str


class DeskRule(_Out):
    """A rule as the staff see it (its staff identity left out)."""
    rule_id: str
    tool: str
    tool_version: str
    conditions: list[RuleCondition]
    max_per_day: int
    amount_arg: str | None = None
    max_amount_per_day: float | None = None
    expires_at: str | None = None
    set_by: str
    state: Literal["on", "off"]
    revision: int
    created_at: str
    updated_at: str
    used_today: int = 0
    amount_today: float | None = None
    expired: bool = False
    recent: list[DeskRuleUse] = Field(default_factory=list)


class DeskRules(_Out):
    rules: list[DeskRule]


class DeskRuleChange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    state: Literal["on", "off", "deleted"]
    revision: int = Field(ge=0, strict=True)


def _unsettled(operations, runs) -> tuple:
    return (operations.c.status == "unknown", operations.c.effect != EffectClass.READ.value,
            runs.c.status.not_in(("admitted", "running")), runs.c.workspace_id.is_(None))


def staff_desk_router(kernel: Any, authenticator: Any, service: Any, approvals: Any, *, gate: Any = None,
                      fallback: bytes | None = None) -> APIRouter:
    """`service` is the feedback service (its `is_staff` is the one staff test), `approvals` the host's
    `ApprovalDecisions`; `gate` and `fallback` give the conversation handles' key, as for the conversation reads."""
    from agentogami.hosts.api import bearer
    router = APIRouter(prefix="/api/staff-desk", tags=["staff desk"])
    token = bearer(authenticator)
    fallback = fallback if fallback is not None else secrets.token_bytes(32)

    async def staff(request: Request) -> Principal:
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer ") and header[7:].strip().startswith(SESSION_PREFIX):
            raise HTTPException(403, "the staff desk is the client's staff's")
        principal = await token(request)
        if principal.kind is not PrincipalKind.USER or not await service.is_staff(principal):
            raise HTTPException(403, "the staff desk is the client's staff's")
        return principal

    async def messages_before(uow, run_ids) -> dict[str, list[str]]:
        """{run: the last messages of its own visitor in its conversation, up to its own, oldest first}. A schedule's or a webhook's
        run has no visitor who asked: none."""
        runs = tables.runs
        earlier = runs.alias("earlier")
        last = (select(earlier.c.input, earlier.c.created_at, earlier.c.run_id.label("earlier_id")).where(
            *in_scope(earlier, uow.scope), earlier.c.session_id == runs.c.session_id, earlier.c.parent_run_id.is_(None),
            earlier.c.principal["subject_id"].astext == runs.c.principal["subject_id"].astext, earlier.c.created_at <= runs.c.created_at)
            .order_by(earlier.c.created_at.desc(), earlier.c.run_id.desc()).limit(ASKED_MESSAGES).lateral("last"))
        kept: dict[str, list[str]] = {}
        for row in (await uow.session.execute(select(runs.c.run_id, last.c.input).select_from(runs.join(last, true())).where(
                *in_scope(runs, uow.scope), runs.c.run_id.in_(run_ids),
                ~runs.c.session_id.startswith(SCHEDULE_PREFIX, autoescape=True), ~runs.c.session_id.startswith(WEBHOOK_PREFIX, autoescape=True))
                .order_by(runs.c.run_id, last.c.created_at, last.c.earlier_id))).all() if run_ids else ():
            kept.setdefault(row.run_id, []).append(row.input)
        return kept

    @router.get("", summary="What waits on the client's staff")
    async def desk(principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        from datetime import timedelta
        from agentogami.hosts.handoff_contacts import contacts_of, erased_of
        rows, _ = await approvals.list_pending(principal, limit=MAX_APPROVAL_PAGE)
        held = keys_of(await _root_key(kernel, gate, fallback))
        runs, cards, operations = tables.runs, tables.approvals, tables.operations
        now = kernel.clock()
        async with kernel.host.units(scope_of(principal)) as uow:
            # The hand-offs nobody took in time (expired, or pending past their expiry before the scanner swept them)
            missed = [dict(row) for row in (await uow.session.execute(
                select(cards.c.approval_id, cards.c.run_id, cards.c.tool, cards.c.digest, cards.c.revision, cards.c.expires_at,
                       operations.c.args, operations.c.description, operations.c.resource_key).select_from(cards.outerjoin(
                           operations, (operations.c.op_id == cards.c.op_id) & (operations.c.client_id == cards.c.client_id)
                           & (operations.c.tenant_id == cards.c.tenant_id))).where(
                    *in_scope(cards, uow.scope), cards.c.tool == HANDOFF_TOOL,
                    (cards.c.status == "expired") | ((cards.c.status == "pending") & (cards.c.expires_at <= now)),
                    cards.c.expires_at > now - timedelta(days=MISSED_DAYS))
                .order_by(cards.c.expires_at.desc(), cards.c.approval_id).limit(MAX_MISSED))).mappings()]
            wanted = [row["run_id"] for row in [*rows, *missed]]
            found = {row.run_id: row for row in (await uow.session.execute(
                select(runs.c.run_id, runs.c.session_id, runs.c.input, runs.c.principal).where(
                    *in_scope(runs, uow.scope), runs.c.run_id.in_(wanted)))).all()} if wanted else {}
            handoffs = [row["approval_id"] for row in [*rows, *missed] if row["tool"] == HANDOFF_TOOL]
            contacts = await contacts_of(uow.session, uow.scope.client_id, uow.scope.tenant_id, handoffs)
            erased = await erased_of(uow.session, uow.scope.client_id, uow.scope.tenant_id, handoffs)
            # The writes nobody could confirm. One of a run still at work is not listed: its own lookup may settle it. One of a
            # workspace's run is its owner's, in their own conversation (hosts/unknown_routes.py), and never the desk's
            asked = runs.alias("asked")
            unknown = (await uow.session.execute(select(
                operations.c.op_id, operations.c.tool, operations.c.description, operations.c.args, operations.c.digest,
                operations.c.created_at, asked.c.run_id, asked.c.session_id, asked.c.input).select_from(operations.join(
                    runs, runs.c.run_id == operations.c.run_id).join(asked, asked.c.run_id == runs.c.root_run_id)).where(
                *in_scope(operations, uow.scope), *in_scope(runs, uow.scope), *in_scope(asked, uow.scope), *_unsettled(operations, runs))
                .order_by(operations.c.created_at, operations.c.op_id).limit(MAX_UNKNOWN))).all()
            said = await messages_before(uow, [*found, *(row.run_id for row in unknown)])

        def unknown_item(row) -> DeskUnknown:
            public = row.session_id.startswith(SERVED_PREFIXES)
            return DeskUnknown(
                op_id=row.op_id, run_id=row.run_id, conversation=handle_of(held.session, row.session_id) if public else None,
                channel=("widget" if row.session_id.startswith("widget:") else "api") if public else None,
                question=admin_redact(row.input)[:QUESTION_CHARS], asked=last_asked(said.get(row.run_id, [])), tool=row.tool, description=admin_redact(row.description or ""),
                args=admin_redact(row.args if isinstance(row.args, dict) else {}), digest=row.digest, since=row.created_at.isoformat())

        def reach_of(row, run) -> DeskReach | None:
            if row["tool"] != HANDOFF_TOOL:
                return None
            if row["approval_id"] in erased:
                return DeskReach(kind="none")
            left = contacts.get(row["approval_id"])
            if left is not None:
                return DeskReach(kind=left["kind"], value=left["contact"], name=left["name"])
            subject = (run.principal or {}).get("subject_id", "") if run is not None and isinstance(run.principal, dict) else ""
            if isinstance(subject, str) and subject.startswith(USER_PREFIX) and len(subject) > len(USER_PREFIX):
                return DeskReach(kind="signed", value=subject[len(USER_PREFIX):])
            return DeskReach(kind="none")

        def item(row, *, missed: bool = False) -> DeskApproval:
            run = found.get(row["run_id"])
            reach = reach_of(row, run)
            if row["approval_id"] in erased or (missed and reach is not None and reach.kind == "none"):
                # A hand-off nobody took and nobody can follow up (no contact left, or it was erased with
                # the person) keeps nothing of the visitor on the list: no question, summary or conversation. nor does
                # any card whose visitor an end user's erasure removed, waiting or missed, signed or by address
                run, args = None, {key: value for key, value in (row["args"] or {}).items() if key == "reason"}
            else:
                args = row["args"] if isinstance(row["args"], dict) else {}
            session = run.session_id if run is not None else ""
            public = session.startswith(SERVED_PREFIXES)
            return DeskApproval(
                kind="handoff" if row["tool"] == HANDOFF_TOOL else "write", approval_id=row["approval_id"], run_id=row["run_id"],
                conversation=handle_of(held.session, session) if public else None,
                channel=("widget" if session.startswith("widget:") else "api") if public else None,
                question=admin_redact(run.input)[:QUESTION_CHARS] if run is not None else "",
                asked=last_asked(said.get(row["run_id"], [])) if run is not None else [],
                tool=row["tool"], description=admin_redact(row.get("description") or ""), args=admin_redact(args),
                resource_key=row.get("resource_key"), digest=row["digest"], revision=row["revision"],
                expires_at=row["expires_at"] if isinstance(row["expires_at"], str) else row["expires_at"].isoformat(),
                reach=reach)
        return JSONResponse(StaffDesk(approvals=[item(row) for row in rows], missed=[item(row, missed=True) for row in missed],
                                      unknown=[unknown_item(row) for row in unknown],
                                      day_limit=await day_limit_today(kernel, principal)).model_dump(mode="json"))

    @router.post("/unknown/{op_id}", summary="Say whether a write nobody could confirm happened")
    async def resolve(op_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")], request: Request,
                      principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        """A person's own declaration, recorded by dispatch's one resolution writer (invariants 1, 3 and 6): nothing is sent, and no
        run goes on by it. The tool may be used again after it, each call with its own approval."""
        from agentogami.kernel.dispatch.resolution import OperatorQueue
        try:
            body = DeskResolution.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "invalid resolution") from None

        async def authorize(uow, operation) -> None:
            runs, operations = tables.runs, tables.operations
            if not await service.is_staff(principal) or (await uow.session.execute(select(operations.c.op_id).select_from(
                    operations.join(runs, runs.c.run_id == operations.c.run_id)).where(
                    *in_scope(operations, uow.scope), *in_scope(runs, uow.scope), operations.c.op_id == operation.op_id,
                    runs.c.workspace_id.is_(None)))).first() is None:
                raise NotFound("no such write")
        evidence = {"source": "person", **({} if body.note is None else {"note": body.note})}
        try:
            done = await OperatorQueue(kernel.host.units, authenticator, clock=kernel.clock).resolve_operation(
                op_id, OperationResolution(body.resolution), evidence, principal, authorize=authorize, digest=body.digest)
        except NotFound:
            raise HTTPException(404, "no such write") from None
        except Conflict:
            raise HTTPException(409, "the write is settled already, or it is not the one shown") from None
        return JSONResponse({"op_id": done.op_id, "resolution": done.resolution.value})

    # ---- approval by rule --------------------------------------------------------------------------------------
    from agentogami.kernel.policy import by_rule

    async def parsed(request: Request, model):
        try:
            return model.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "invalid rule") from None

    def refused(code: str) -> JSONResponse:
        return JSONResponse({"detail": "the rule was refused", "code": code}, status_code=403 if code == "not_staff" else 422)

    @router.get("/rules", summary="The approval rules and their use")
    async def rules(principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        try:
            items = await by_rule.listing(kernel.host.units, authenticator, principal, kernel.clock)
        except by_rule.RuleRefused as error:
            return refused(error.code)
        return JSONResponse(DeskRules(rules=[DeskRule.model_validate(item) for item in items]).model_dump(mode="json"))

    @router.post("/rules", summary="Set a rule from a card", status_code=201)
    async def add_rule(request: Request, principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        body = await parsed(request, RuleAdd)
        draft = RuleDraft.model_validate(body.model_dump(exclude={"from_approval", "set_by"}))
        try:
            rule = await by_rule.add(kernel.host.units, authenticator, principal, from_approval=body.from_approval,
                                     draft=draft, set_by=body.set_by, now=kernel.clock, never=(HANDOFF_TOOL,))
        except NotFound:
            raise HTTPException(404, "no such card") from None
        except by_rule.RuleRefused as error:
            return refused(error.code)
        return JSONResponse(DeskRule.model_validate(rule.model_dump(mode="json", exclude={"staff_subject"}))
                            .model_dump(mode="json"), status_code=201)

    @router.post("/rules/{rule_id}", summary="Switch a rule on or off, or delete it")
    async def change_rule(rule_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")], request: Request,
                          principal: Annotated[Principal, Depends(staff)]) -> JSONResponse:
        body = await parsed(request, DeskRuleChange)
        try:
            rule = await by_rule.change(kernel.host.units, authenticator, principal, rule_id, revision=body.revision,
                                        state=body.state, now=kernel.clock)
        except NotFound:
            raise HTTPException(404, "no such rule") from None
        except by_rule.RuleRefused as error:
            return refused(error.code)
        if rule is None:
            raise HTTPException(409, "the rule changed meanwhile")
        return JSONResponse({"rule_id": rule.rule_id, "state": body.state,
                             "revision": rule.revision if body.state != "deleted" else None})

    return router
