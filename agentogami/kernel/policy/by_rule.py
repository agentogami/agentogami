"""Approval by rule, inside admission, and the staff's functions that set rules.

**At admission** (`dispatch/admission.py`, check 4, where a new call would otherwise return its `Ask` for a card):
`choose` reads the rules of this exact tool, and for each one that is current and matches the call's canonical arguments it locks
the rule's row, reads it again, re-checks the staff identity that set it with its *current* authority (the reviewer check
`consume` makes for a person's approval) and counts what the rule approved in the last `RULE_WINDOW_S` from dispatch's and
policy's own rows (`approvals` decided by `rule:<id>` and their operations' arguments). The first rule with room is chosen;
none, and the call gets the ordinary card. `record` then writes the approval in the same transaction, after the operation row
(its foreign key): the exact op, digest, tool version and reviewers' rule of a person's card, decided by `rule:<rule_id>`,
consumed at once, with a note naming the rule, its revision and the staff member who set it, and an `approval.decided` event.
Everything the admission transaction does after that (resource, budget, intent) is unchanged, and a rollback takes the approval
with it, so a limit counts only admitted calls.

The client's own word for an action (`by_word.py`) is recorded here in the same way.

**Never by rule** (fail closed): a tool compose did not name eligible (`Admission.rule_tools`: a built agent's connector-recipe
and custom-tool writes and its email capability's `send_email`, never a brain tool, a gate, a hand-off, an MCP server's write, an operator action), an effect that is
not a write, a run that is a child, an approval for no-progress, a reviewers' rule for a named person or more than one reviewer,
and a self-test world (compose passes no rule tools there: the self-test host decides).

**Setting rules** (`add`, `change`, `listing`): only for a principal whose current authority is client staff, called only by
the served agent's staff route (`hosts/staff_desk.py`), which only the deployer reaches with the staff token on behalf of the
Studio's route handling a signed-in staff member's own request. A rule is made from a card: its tool and version are the card's
operation's, and a condition can name only an argument that card carried.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, select

from agentogami.contracts import (ApprovalStatus, Ask, EffectClass, EventDraft, NotFound, PreparedAction, Principal,
                                PrincipalKind, Run, ToolSpec)
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import approval_rule_rows as rows
from agentogami.kernel.policy.approval_rows import insert_approval, set_approval_status
from agentogami.kernel.policy.approval_rules import (MAX_RULES, RECENT_RULE_APPROVALS, RULE_ACTOR_PREFIX, RULE_WINDOW_S,
                                                   ApprovalRule, RuleDraft, amount_of, current, has_room, matches, rule_actor)
from agentogami.kernel.policy.authority import CurrentAuthority, CurrentIdentity
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope

__all__ = ["RuleChoice", "RuleRefused", "WRITE_EFFECTS", "add", "change", "choose", "current_identity", "listing", "note_of", "recent", "record",
           "usage"]

WRITE_EFFECTS = frozenset({EffectClass.WRITE_IDEMPOTENT, EffectClass.WRITE_RECONCILABLE, EffectClass.WRITE_UNSAFE})


class RuleRefused(Exception):
    """A rule the staff route refuses; `code` is a fixed word the Studio shows a sentence for."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RuleChoice:
    rule: ApprovalRule
    approval_id: str
    status_reason = "rule"

    @property
    def actor(self) -> str:
        return rule_actor(self.rule.rule_id)

    @property
    def note(self) -> str:
        return note_of(self.rule)

    @property
    def facts(self) -> dict[str, Any]:
        return {"rule_id": self.rule.rule_id, "rule_revision": self.rule.revision, "set_by": self.rule.set_by}


def _staff(giver: CurrentIdentity | None, client_id: str, tenant_id: str, subject_id: str) -> bool:
    return (isinstance(giver, CurrentIdentity) and giver.principal.kind is PrincipalKind.USER and giver.client_staff is True
            and (giver.principal.client_id, giver.principal.tenant_id, giver.principal.subject_id)
            == (client_id, tenant_id, subject_id))


async def current_identity(authority, client_id, tenant_id, subject_id):
    try:
        return None if authority is None else await authority.current(client_id, tenant_id, subject_id)
    except Exception:   # noqa: BLE001 - fail closed: an unreadable authority approves nothing
        return None


async def usage(uow, rule: ApprovalRule, now: datetime) -> tuple[int, Decimal]:
    """What `rule` approved in the window ending `now`: the count, and the sum of its amount argument."""
    approvals, ops = tables.approvals, tables.operations
    found = (await uow.session.execute(select(ops.c.args).select_from(approvals.join(ops, and_(
        ops.c.op_id == approvals.c.op_id, ops.c.client_id == approvals.c.client_id))).where(
        *in_scope(approvals, uow.scope), *in_scope(ops, uow.scope), approvals.c.decided_by == rule_actor(rule.rule_id),
        approvals.c.decided_at > now - timedelta(seconds=RULE_WINDOW_S)))).scalars().all()
    amount = sum((amount_of(rule, args) or Decimal(0) for args in found), Decimal(0)) if rule.amount_arg else Decimal(0)
    return len(found), amount


async def choose(uow, run: Run, prepared: PreparedAction, tool: ToolSpec, ask: Ask, *, authority: CurrentAuthority | None,
                 now: datetime) -> RuleChoice | None:
    """The rule that approves this call now, or None (the call then gets the ordinary card). The caller holds the run lock and
    the shared policy lock, has set the transaction's lock timeout, and commits or rolls back."""
    reviewers = ask.reviewers
    if (tool.effect not in WRITE_EFFECTS or prepared.effect is not tool.effect or run.parent_run_id is not None
            or reviewers.subject_id is not None or reviewers.count != 1 or not reviewers.roles or ask.reason == "no_progress"):
        return None
    args = prepared.model_dump(mode="json")["args"]
    rules = tables.approval_rules
    found = (await uow.session.execute(select(rules.c.rule_id).where(
        *in_scope(rules, uow.scope), rules.c.tool == prepared.tool, rules.c.state == "on",
    ).order_by(rules.c.rule_id))).scalars().all()
    for rule_id in found:      # the lock order between rules of one tool: by id
        rule = await rows.lock_rule(uow, rule_id)
        if rule is None or not current(rule, now, tool=tool.name, tool_version=tool.version) or not matches(rule, args):
            continue
        giver = await current_identity(authority, run.client_id, run.tenant_id, rule.staff_subject)
        if (not _staff(giver, run.client_id, run.tenant_id, rule.staff_subject) or not (reviewers.roles & giver.roles)
                or (reviewers.not_requester and rule.staff_subject == run.principal.subject_id)):
            continue
        used, spent = await usage(uow, rule, now)
        if has_room(rule, used_count=used, used_amount=spent, amount=amount_of(rule, args)):
            return RuleChoice(rule=rule, approval_id=uuid.uuid4().hex)
    return None


def note_of(rule: ApprovalRule) -> str:
    return f"Approved by rule {rule.rule_id} (revision {rule.revision}), set by {rule.set_by}"[:500]


async def record(uow, choice, prepared: PreparedAction, run: Run, ask: Ask, *, policy_revision: int,
                 now: datetime) -> str:
    """The approval `choice` (a `RuleChoice`, or the client's word: `by_word.WordChoice`) gives this call, decided and consumed, in
    the admission's unit after the operation row."""
    pending = await insert_approval(uow, op_id=prepared.op_id, run_id=run.run_id, tool=prepared.tool,
        tool_version=prepared.tool_version, digest=prepared.digest, requested_by=run.principal.subject_id,
        reviewers=ask.reviewers, policy_revision=policy_revision, expires_at=run.deadline, approval_id=choice.approval_id)
    approved = await set_approval_status(uow, pending.approval_id, expected_revision=pending.revision,
        status=ApprovalStatus.APPROVED, decided_by=choice.actor, note=choice.note, status_reason=choice.status_reason,
        decided_at=now)
    await set_approval_status(uow, pending.approval_id, expected_revision=approved.revision,
        status=ApprovalStatus.CONSUMED, consumed_at=now)
    emit(uow, EventDraft(type="approval.decided", run_id=run.run_id, segment_id=None, op_id=prepared.op_id, attempt_id=None,
        payload={"approval_id": pending.approval_id, "decision": "approve", "revision": approved.revision,
                 "decided_by": choice.actor, **choice.facts}))
    return pending.approval_id


# ---- the staff's functions (the served agent's staff route) ---------------------------------------------------------------

async def _require_staff(uow, authority, principal: Principal) -> None:
    giver = await current_identity(authority, principal.client_id, principal.tenant_id, principal.subject_id)
    if not _staff(giver, principal.client_id, principal.tenant_id, principal.subject_id):
        raise RuleRefused("not_staff")


async def recent(uow, rule_id: str) -> list[dict[str, Any]]:
    """The rule's last automatic approvals, newest first: when, the approval, and the exact arguments."""
    approvals, ops = tables.approvals, tables.operations
    found = (await uow.session.execute(select(approvals.c.approval_id, approvals.c.decided_at, ops.c.args, ops.c.status)
        .select_from(approvals.join(ops, and_(ops.c.op_id == approvals.c.op_id, ops.c.client_id == approvals.c.client_id)))
        .where(*in_scope(approvals, uow.scope), *in_scope(ops, uow.scope), approvals.c.decided_by == rule_actor(rule_id))
        .order_by(approvals.c.decided_at.desc()).limit(RECENT_RULE_APPROVALS))).mappings().all()
    return [{"approval_id": row["approval_id"], "decided_at": row["decided_at"].isoformat(), "args": row["args"],
             "status": row["status"]} for row in found]


async def listing(units, authority, principal: Principal, now: Callable[[], datetime]) -> list[dict[str, Any]]:
    """Every rule of this tenant, oldest first, with today's use against its limits and its last automatic approvals."""
    from agentogami.kernel.policy.tenancy import scope_of
    async with units(scope_of(principal)) as uow:
        await _require_staff(uow, authority, principal)
        rules = tables.approval_rules
        found = (await uow.session.execute(select(rules).where(*in_scope(rules, uow.scope))
                                          .order_by(rules.c.created_at, rules.c.rule_id))).mappings().all()
        moment, items = now(), []
        for row in found:
            rule = rows.rule_from_row(row)
            used, spent = await usage(uow, rule, moment)
            items.append({**rule.model_dump(mode="json", exclude={"staff_subject"}), "used_today": used,
                          "amount_today": float(spent) if rule.amount_arg else None,
                          "expired": rule.expires_at is not None and rule.expires_at <= moment,
                          "recent": await recent(uow, rule.rule_id)})
        return items


async def add(units, authority, principal: Principal, *, from_approval: str, draft: RuleDraft, set_by: str,
              now: Callable[[], datetime], never: Iterable[str] = ()) -> ApprovalRule:
    """A new rule, from the card `from_approval` (its tool, version and arguments). Refused with a code: `not_staff`, `bad_setter`,
    `not_eligible` (not a write, or a tool in `never`), `unknown_argument`, `amount_not_a_number`, `expired`, `too_many`."""
    from agentogami.kernel.policy.tenancy import scope_of
    if set_by.startswith(RULE_ACTOR_PREFIX) or not set_by.strip():
        raise RuleRefused("bad_setter")     # a setter is a person, never a rule's own actor
    async with units(scope_of(principal)) as uow:
        await _require_staff(uow, authority, principal)
        approval = await ApprovalRepository(uow.session, uow.scope).get(from_approval)      # NotFound: another tenant's too
        operation = await OperationRepository(uow.session, uow.scope).get(approval.op_id)
        if operation.effect not in WRITE_EFFECTS or operation.tool in set(never):
            raise RuleRefused("not_eligible")
        args = operation.model_dump(mode="json")["args"]
        if any(condition.op != "absent" and condition.arg not in args for condition in draft.conditions):
            raise RuleRefused("unknown_argument")
        if draft.amount_arg is not None and amount_of(draft, args) is None:
            raise RuleRefused("amount_not_a_number")
        moment = now()
        if draft.expires_at is not None and draft.expires_at <= moment:
            raise RuleRefused("expired")
        rules = tables.approval_rules
        held = (await uow.session.execute(select(func.count()).select_from(rules).where(
            *in_scope(rules, uow.scope)))).scalar_one()
        if held >= MAX_RULES:
            raise RuleRefused("too_many")
        return await rows.insert_rule(uow, rule_id=uuid.uuid4().hex, tool=operation.tool,
            tool_version=operation.tool_version, draft=draft, set_by=set_by[:200], staff_subject=principal.subject_id,
            now=moment)


async def change(units, authority, principal: Principal, rule_id: str, *, revision: int, state: str,
                 now: Callable[[], datetime]) -> ApprovalRule | None:
    """Switch a rule on or off, or delete it (`state` = `deleted`), at the revision the staff member saw. None: the rule
    changed meanwhile (a conflict). `NotFound`: no such rule in this tenant."""
    from agentogami.kernel.policy.tenancy import scope_of
    async with units(scope_of(principal)) as uow:
        await _require_staff(uow, authority, principal)
        held = await rows.lock_rule(uow, rule_id)
        if held is None:
            raise NotFound("approval rule")
        if state == "deleted":
            return held if await rows.delete_rule(uow, rule_id, expected_revision=revision) else None
        return await rows.change_rule(uow, rule_id, expected_revision=revision, state=state, now=now())

