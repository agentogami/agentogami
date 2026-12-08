"""`policy.scopes_for`: the scopes a principal holds, from what the host granted and what the spec's roles
allow (work item 02.81; design §12.2 L1196-1199, §5 L420-423 (I4); spec 02 dispatch-policy §4 `scopes_for`
row).

A pure function over three records, like `evaluate`: it reads no clock, store or global, and it fails
closed. The host calls it when it builds a `Principal`; policy never reads a record of the host's.
"""

from __future__ import annotations

from collections.abc import Iterable

from agentogami.contracts import PolicySpec



# are the union of the permissions of the roles in the user's own database record, and no config file grants
# one), with a change: reference's roles are the grant; here the grant is the host's record (`granted`),
# and the spec's roles, which the brain can write, only intersect it.
def scopes_for(granted: Iterable[str], roles: Iterable[str], spec: PolicySpec) -> frozenset[str]:
    """The effective scopes: `granted` ∩ (the union of `spec.roles[r]` for each role `r` in `roles`).

    `policy.roles` in the AgentSpec is a ceiling and never a grant. `granted` and `roles` come from the
    host's record, which a person owns and agent tools cannot write; a spec the brain writes can therefore
    narrow what a principal may do but can never widen it (design I4).

    - A spec with no `roles` narrows nothing: the result is `granted`.
    - A spec with roles gives only the scopes of the roles the record names. A role the spec does not define
      gives none, a record that names no role gives the empty set, and a scope that only a role names (that is
      not granted) is never in the result.

    Role names match exactly. `granted` and `roles` are read once each, so a generator is fine; a bare string
    is refused (it would be read as one character per scope or role).
    """
    if isinstance(granted, (str, bytes)) or isinstance(roles, (str, bytes)):
        raise TypeError("granted scopes and roles are collections of names, not one string")
    held = frozenset(granted)
    named = frozenset(roles)
    if not spec.roles:
        return held
    ceiling = frozenset().union(*(spec.roles.get(role, ()) for role in named))
    return held & ceiling
