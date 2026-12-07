"""slice 2: the live identity registry knows the people invited into an account (offline, no database).

The registry is the ONE source the API's authenticator and the kernel's authority read (`hosts/identity_registry.py`), so the
membership rules are attacked on it directly: a member is `(client, <team account>, invite_account(email))` with no scopes and never
staff or an admin; the switch off loads and joins nothing; the deploy file's person and a panel admin are never members; a membership
counts only while its account has a live owner (an owner removed takes every member with them); while a member, the person's own
principal key is not on the list (their own schedules and triggers fail closed) and comes back when they leave; a member key that
would meet a token's or another person's is refused, and so is inviting the account's own owner.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from test_google_signin import OWNER, allow_entry, google_spec

from agentogami.contracts import PolicySpec, PrincipalKind, SecretRef
from agentogami.hosts.identity_registry import IdentityRegistry, RegistryRefused, invite_account
from agentogami.kernel.compose import TokenSpec
from agentogami.kernel.policy.account_members import Membership
from agentogami.kernel.policy.google_invites import Invite

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
GRANT = {"scopes": ["text.read", "workspace.build"], "roles": ["client"], "client_staff": False}
MIA = "mia@example.com"
PAT = "pat@example.com"   # a panel person who owns an account of their own


def registry(*allow: dict, team: bool = True, tokens: tuple[TokenSpec, ...] = ()) -> IdentityRegistry:
    spec = google_spec(*(allow or (allow_entry(),)), invite_grant=GRANT)
    return IdentityRegistry(spec, client_id="c1", policy=PolicySpec(), tokens=tokens, team=team)


def invite(email: str, admin: bool = False) -> Invite:
    return Invite(email, invite_account(email), admin, "u9", NOW)


def joined(email: str, account: str) -> Membership:
    return Membership(client_id="c1", account=account, email=email, member=invite_account(email), invited_by=account,
                      invited_at=NOW, expires_at=NOW + timedelta(days=14), accepted_at=NOW, removed_at=None, removed_by=None,
                      revision=2)


def key(principal) -> tuple[str, str, str]:
    return (principal.client_id, principal.tenant_id, principal.subject_id)


def test_a_member_is_the_team_accounts_person_with_no_scopes_never_staff_or_admin() -> None:
    reg = registry()
    member = reg.join(joined(MIA, "owner"))
    you = invite_account(MIA)
    assert (member.role, member.team, member.account, member.user, member.admin) == ("member", "owner", you, you, False)
    principal = reg[MIA].principal
    assert key(principal) == ("c1", "owner", you) and principal.scopes == frozenset() and principal.kind is PrincipalKind.USER
    identity = reg.current("c1", "owner", you)
    assert identity == reg[MIA].identity and identity.client_staff is False and identity.roles == frozenset({"client"})
    assert reg[MIA].operator is None and reg.current("c1", "c1", you) is None, "never the operator"
    assert reg.is_member(principal) and not reg.is_member(reg[OWNER].principal)
    assert reg.member(OWNER).role == "owner" and reg.member(OWNER).team is None
    assert reg.email_of("c1", "owner", you) == MIA, "the one email this exact person signs in with"
    assert [m.email for m in reg.team_members("owner")] == [MIA]


def test_the_switch_off_joins_and_loads_nothing() -> None:
    reg = registry(team=False)
    assert reg.team_enabled is False
    with pytest.raises(RegistryRefused) as off:
        reg.join(joined(MIA, "owner"))
    assert off.value.code == "team_off"
    reg.load([], memberships=[joined(MIA, "owner")])
    assert MIA not in reg and reg.current("c1", "owner", invite_account(MIA)) is None


def test_while_a_member_the_own_principal_is_off_the_list_and_returns_on_leaving() -> None:
    reg = registry()
    reg.load([invite(MIA)])
    own = ("c1", invite_account(MIA), invite_account(MIA))
    assert reg.current(*own) is not None and reg.member(MIA).role == "owner"
    reg.join(joined(MIA, "owner"))
    assert reg.current(*own) is None, "own schedules and triggers fail closed while a member"
    assert key(reg[MIA].principal) == ("c1", "owner", invite_account(MIA)) and reg.member(MIA).source == "panel"
    assert reg.email_of("c1", invite_account(MIA), invite_account(MIA)) is None, "the hidden own principal answers nothing"
    reg.leave(MIA)
    assert reg.current(*own) is not None and key(reg[MIA].principal) == own and reg.member(MIA).role == "owner"
    assert reg.current("c1", "owner", invite_account(MIA)) is None
    with pytest.raises(RegistryRefused) as gone:
        reg.leave(MIA)
    assert gone.value.code == "not_found"


def test_the_deploy_files_person_and_a_panel_admin_are_never_members() -> None:
    reg = registry()
    reg.load([invite(PAT), invite("boss@example.com", admin=True)])
    for email, code in ((OWNER, "file_person"), ("boss@example.com", "admin")):
        with pytest.raises(RegistryRefused) as refused:
            reg.check_join(invite_account(PAT), email)
        assert refused.value.code == code
    # rows written before the person became one are ignored at start: the file and the admin flag win
    reg.load([invite(PAT), invite("boss@example.com", admin=True)],
             memberships=[joined(OWNER, invite_account(PAT)), joined("boss@example.com", invite_account(PAT))])
    assert reg.member(OWNER).role == "owner" and reg.member("boss@example.com").role == "owner"
    assert reg.current("c1", invite_account(PAT), invite_account("boss@example.com")) is None


def test_a_membership_counts_only_while_its_account_has_a_live_owner() -> None:
    reg = registry()
    reg.load([invite(PAT)], memberships=[joined(MIA, invite_account(PAT))])
    team = invite_account(PAT)
    assert reg.member(MIA).team == team and reg.current("c1", team, invite_account(MIA)) is not None
    reg.remove(PAT)   # the admin removes the owner
    assert MIA not in reg and reg.current("c1", team, invite_account(MIA)) is None, "every member goes with the owner"
    with pytest.raises(RegistryRefused) as no_owner:
        reg.check_join(team, "new@example.com")
    assert no_owner.value.code == "no_owner"
    reg.add(invite(PAT))
    assert reg.member(MIA).team == team, "the owner back: the membership row counts again"
    # an owner who is a member of another account is no owner: their own members wait too (one account at a time)
    reg.join(joined(PAT, "owner"))
    assert MIA not in reg and reg.member(PAT).team == "owner"
    with pytest.raises(RegistryRefused) as member_owner:
        reg.check_join(team, "new@example.com")
    assert member_owner.value.code == "no_owner"


def test_inviting_the_owner_or_a_key_that_meets_a_token_or_another_person_is_refused() -> None:
    you = invite_account(MIA)
    token = TokenSpec(token=SecretRef(secret="t"), account="owner", user=you, scopes=("text.read",), roles=("client",))
    reg = registry(tokens=(token,))
    reg.load([invite(PAT)])
    with pytest.raises(RegistryRefused) as clash:
        reg.check_join("owner", MIA)
    assert clash.value.code == "exists", "the token answers first for that key: never two answers"
    with pytest.raises(RegistryRefused) as again:
        reg.join(joined(MIA, "owner"))
    assert again.value.code == "exists" and MIA not in reg
    with pytest.raises(RegistryRefused) as self_:
        reg.check_join(invite_account(PAT), PAT)
    assert self_.value.code == "self"
    other = registry(allow_entry(), allow_entry("rita@example.com", "owner", invite_account("zed@example.com")))
    with pytest.raises(RegistryRefused) as person:
        other.check_join("owner", "zed@example.com")
    assert person.value.code == "exists", "a file person already has that key"
    # at start, a row whose key meets a token's is ignored, never a second answer
    reg.load([invite(PAT)], memberships=[joined(MIA, "owner")])
    assert MIA not in reg


def test_a_reader_holds_a_whole_snapshot_never_half_of_a_join() -> None:
    reg = registry()
    before = reg._state
    reg.join(joined(MIA, "owner"))
    assert MIA not in before.members and ("c1", "owner", invite_account(MIA)) not in before.identities
    assert MIA in reg._state.members
