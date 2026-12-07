"""The `approval_rules` row writes (migration 0058; the single-writer map: policy writes `approval_rules`).

- `insert_rule(uow, ...)`: a new rule, switched on, at revision 0, in the caller's unit and tenancy;
- `change_rule(uow, rule_id, *, expected_revision, state, now)`: switch it on or off, only at the revision its caller read;
- `delete_rule(uow, rule_id, *, expected_revision)`: remove it, only at that revision;
- `lock_rule(uow, rule_id)`: read it `FOR UPDATE`, the lock admission holds while it counts the rule's limits.

No business rule lives here: who may set a rule, which tools it may name and when it approves a call are `policy/by_rule.py`'s.
Only policy imports this module (`.importlinter`, `approval-rows-only-in-policy`), so a host, the brain or a tool reaches the table
only through `by_rule`'s staff functions.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, insert, select, update

from agentogami.kernel.policy.approval_rules import ApprovalRule, RuleDraft
from agentogami.kernel.state import SqlUnitOfWork, tables
from agentogami.kernel.state.repositories import in_scope

_COLUMNS = ("rule_id", "tool", "tool_version", "conditions", "max_per_day", "amount_arg", "max_amount_per_day", "expires_at",
            "set_by", "staff_subject", "state", "revision", "created_at", "updated_at")


def rule_from_row(row) -> ApprovalRule:
    values = {name: row[name] for name in _COLUMNS}
    values["conditions"] = tuple(values["conditions"] or ())
    return ApprovalRule.model_validate(values)


def _returning():
    return [getattr(tables.approval_rules.c, name) for name in _COLUMNS]


async def insert_rule(uow: SqlUnitOfWork, *, rule_id: str, tool: str, tool_version: str, draft: RuleDraft, set_by: str,
                      staff_subject: str, now: datetime) -> ApprovalRule:
    scope = uow.scope
    if scope.tenant_id is None:
        raise ValueError("an approval rule belongs to one tenant: a system scope writes none")
    values = draft.model_dump(mode="json")
    inserted = await uow.session.execute(insert(tables.approval_rules).values(
        client_id=scope.client_id, tenant_id=scope.tenant_id, rule_id=rule_id, tool=tool, tool_version=tool_version,
        conditions=values["conditions"], max_per_day=draft.max_per_day, amount_arg=draft.amount_arg,
        max_amount_per_day=None if draft.max_amount_per_day is None else float(draft.max_amount_per_day),
        expires_at=draft.expires_at, set_by=set_by, staff_subject=staff_subject, state="on", revision=0,
        created_at=now, updated_at=now,
    ).returning(*_returning()))
    return rule_from_row(inserted.mappings().one())


async def change_rule(uow: SqlUnitOfWork, rule_id: str, *, expected_revision: int, state: str,
                      now: datetime) -> ApprovalRule | None:
    rules = tables.approval_rules
    changed = await uow.session.execute(update(rules).where(
        rules.c.rule_id == rule_id, rules.c.revision == expected_revision, *in_scope(rules, uow.scope),
    ).values(state=state, revision=rules.c.revision + 1, updated_at=now).returning(*_returning()))
    row = changed.mappings().first()
    return None if row is None else rule_from_row(row)


async def delete_rule(uow: SqlUnitOfWork, rule_id: str, *, expected_revision: int) -> bool:
    rules = tables.approval_rules
    deleted = await uow.session.execute(delete(rules).where(
        rules.c.rule_id == rule_id, rules.c.revision == expected_revision, *in_scope(rules, uow.scope),
    ).returning(rules.c.rule_id))
    return deleted.first() is not None


async def lock_rule(uow: SqlUnitOfWork, rule_id: str) -> ApprovalRule | None:
    rules = tables.approval_rules
    row = (await uow.session.execute(select(*_returning()).where(
        rules.c.rule_id == rule_id, *in_scope(rules, uow.scope)).with_for_update())).mappings().first()
    return None if row is None else rule_from_row(row)
