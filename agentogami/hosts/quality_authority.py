"""Who may run a workspace's self-test (Issue #112; the client's build approval authorizes it).

The self-test of a workspace's build is started and carried out as the workspace's owner: `is_owner` is that the person the
deployment knows NOW (`CurrentIdentity`, read from the live authority, never a request field or the model), a human, is exactly
the workspace's owner; `may_evaluate` adds the evaluate scope. A person with those rights runs their own workspace's self-test
whether or not they are the client's staff: `client_staff` and `tasks.write` are no part of this check any more. A customer holds
`workspace.evaluate` from `hosts/identity_registry.py:CUSTOMER_JOURNEY_SCOPES`. Everything else stays as it was (the owner binding
of the workspace, the build approval, the budgets and the task limits).
"""
from __future__ import annotations

from agentogami.contracts import PrincipalKind
from agentogami.hosts.task_controls import EVALUATE_SCOPE
from agentogami.kernel.policy.authority import CurrentIdentity

__all__ = ["EVALUATE_SCOPE", "is_owner", "may_evaluate"]


def is_owner(current: CurrentIdentity | None, client_id: str, tenant_id: str, subject_id: str) -> bool:
    """`current` is a person, and exactly the workspace's owner."""
    return (current is not None and current.principal.kind is PrincipalKind.USER
            and (current.principal.client_id, current.principal.tenant_id, current.principal.subject_id)
            == (client_id, tenant_id, subject_id))


def may_evaluate(current: CurrentIdentity | None, client_id: str, tenant_id: str, subject_id: str) -> bool:
    """`current` is the workspace's owner and holds the evaluate scope now."""
    return is_owner(current, client_id, tenant_id, subject_id) and EVALUATE_SCOPE in current.principal.scopes
