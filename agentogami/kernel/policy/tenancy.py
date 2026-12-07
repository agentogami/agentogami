"""Tenancy, accounts as tenants and users as subjects (work item 02.83; P-DP1 and design §5 L408, §8.1
L796-797, §14 #12, §16 A3 L1482; spec 02 dispatch-policy §3 L24 and L26, §10 P-DP1; runtime-hosts.md §5 row 02.42).

The hosted platform is one deployment: its `client_id` is the platform, each account is a `tenant_id`, and each of
an account's users is a `subject_id`. Two pure functions keep that rule in one place:

- `principal_for` builds the `Principal` from what the host's authenticator knows: the client, the account and the
  user a token names, the scopes the host's record grants and the roles it names. It is the only place `account_id`
  becomes `tenant_id` and `user_id` becomes `subject_id`, and it refuses the ids that would break the tenancy.
- `scope_of` is the `Scope` every repository and unit of work takes from a principal (design §8.1 L797).

With a scope from `scope_of` in every query, another account's id in arguments returns nothing: the row is
`NotFound`, as an id that does not exist is (scenario #12, I4). The repositories filter on it
(`agentogami.kernel.state.repositories`, 02.10), and `tests/kernel/policy/test_tenancy.py` proves it for two accounts
of one deployment.

Pure, and free of SQLAlchemy on purpose: the package `agentogami.kernel.policy` imports this module, and the client
surface `agentogami.api` reaches policy through dispatch, so policy's package must load no database driver
(`.importlinter`, `api-loads-no-driver-or-sdk`). So it keeps its own copy of the state component's reserved tenant
instead of importing it.

The token table that maps a token to its account and user, and the host that calls these, are 02.42's; a budget
allowance per principal is budget's and the host's (makes it required on the hosted platform).
"""

from __future__ import annotations

from collections.abc import Iterable

from agentogami.contracts import PolicySpec, Principal, PrincipalKind, Scope
from agentogami.kernel.policy.scopes import scopes_for

__all__ = ["CLIENT_WIDE_TENANT", "principal_for", "scope_of"]

# The reserved `tenant_id` of a client-wide row (`agentogami.kernel.state.CLIENT_WIDE_TENANT`; state-events.md L66):
# the rows of `spec_snapshots`, `policy_revisions` and the deployment's budget row belong to the client, not to a
# tenant, and are read by `client_id` and their key alone. No principal's tenant may be this value, or its scope
# would be the scope of those rows. Policy cannot import it (state loads SQLAlchemy), so this is a copy, and
# `tests/kernel/policy/test_tenancy.py::test_account_maps_to_tenant` keeps the two equal.
CLIENT_WIDE_TENANT = "*"


def _name(what: str, value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{what} is a string, not {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{what} is empty")
    return value



# owner are both in the WHERE clause, so an id that is another user's finds nothing), with changes: reference's owner is a
# user id; here the tenant and the client are in every query's WHERE clause (`_ScopedRepository._in_scope`), they
# come from this principal and never from a request, and the account is the tenant while the user is the subject.
def principal_for(
    client_id: str,
    account_id: str,
    user_id: str,
    *,
    granted: Iterable[str],
    roles: Iterable[str],
    spec: PolicySpec,
    kind: PrincipalKind = PrincipalKind.USER,
) -> Principal:
    """The `Principal` of `user_id` in the account `account_id` of the deployment `client_id` (P-DP1):
    `tenant_id` is the account and `subject_id` is the user. The same user id in two accounts is two principals
    (their budget keys, `principal_key`, differ as well).

    `scopes` is `scopes_for(granted, roles, spec)`: `granted` and `roles` come from the host's record,
    which a person owns and agent tools cannot write, and the spec's roles only narrow them.

    Raises `ValueError` for an empty or blank id, and for an account id of `*`, the reserved client-wide tenant
    (an account of that name would read the client-wide rows); `TypeError` for an id that is not a string.
    A host's authenticator calls this once per request, from the record of the token it checked; nothing a
    model or a request body names is an argument.
    """
    _name("the client id", client_id)
    _name("the account id", account_id)
    _name("the user id", user_id)
    if account_id == CLIENT_WIDE_TENANT:
        raise ValueError(
            f"the account id {CLIENT_WIDE_TENANT!r} is reserved for the client-wide rows (state-events.md L66)"
        )
    return Principal(
        client_id=client_id,
        tenant_id=account_id,
        subject_id=user_id,
        kind=kind,
        scopes=scopes_for(granted, roles, spec),
    )


# Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_runs.py:_load_owned_run (L1045-1046 and
# L1052-1053: a run the caller does not own answers with the same 404 as one that does not exist) and
# _request_owns_run (L1023-1033: a run with no owner is not the caller's, "ownerless = fail-closed"), with changes:
# the owner is the principal's client and tenant, and the answer is the repository's `NotFound`; a principal
# without a usable tenant has no scope at all.
def scope_of(principal: Principal) -> Scope:
    """The tenancy of `principal`'s queries: its client and its own tenant (design §8.1 L797). Every repository and
    unit of work takes this, so no query reads a row of another client or tenant.

    A principal's scope is never the system scope: `tenant_id` is the principal's tenant and never `None`.
    `Scope.system(client_id)` is for jobs that act for no principal and work across the tenants of one client: the
    outbox relay, the run scanner and the worker's claim, and the artifact store's sweep. A request path does not
    build one.

    Raises `ValueError` for a principal whose tenant is `*`, the reserved client-wide tenant: that scope would read
    the client-wide rows (`principal_for` refuses it too; this guards a principal built another way).
    """
    if principal.tenant_id == CLIENT_WIDE_TENANT:
        raise ValueError(
            f"a principal's tenant cannot be {CLIENT_WIDE_TENANT!r}, the reserved tenant of client-wide rows"
        )
    return Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)
