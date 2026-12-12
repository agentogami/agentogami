"""The live identity registry, the admin principal's reach, and the deploy-file fields (offline, no database).

The registry is the ONE source the API's authenticator and the kernel's authority read (`hosts/identity_registry.py`), so these
cases attack it directly: the file wins over a panel row, invites off ignore rows, a derived account that meets another person's
principal is refused, a reader's snapshot is never half-changed, and the admin principal exists on `/api/admin` routes and
nowhere else (a route built with the plain `bearer` never sees it; only `admin_bearer` asks for it, and only the admin routers
use that).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import Depends
from pydantic import ValidationError
from test_google_signin import OWNER, Setup, allow_entry, google_spec, owner_token

from agentogami.contracts import PolicySpec, Principal
from agentogami.hosts.api import admin_bearer, bearer
from agentogami.hosts.identity_registry import IdentityRegistry, RegistryRefused, invite_account
from agentogami.kernel.compose import GoogleAllowSpec, GoogleSpec
from agentogami.kernel.policy.google_invites import Invite

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
GRANT = {"scopes": ["text.read"], "roles": ["client"], "client_staff": False}
REPO = Path(__file__).resolve().parents[2]


def registry(*allow: dict, grant: dict | None = GRANT) -> IdentityRegistry:
    spec = google_spec(*allow, **({} if grant is None else {"invite_grant": grant}))
    return IdentityRegistry(spec, client_id="c1", policy=PolicySpec())


def invite(email: str, admin: bool = False, by: str = "u9") -> Invite:
    return Invite(email, invite_account(email), admin, by, NOW)


# --- the account id ---------------------------------------------------------------------------------------------------


def test_the_invited_account_is_a_deterministic_id_from_the_email_and_never_the_email() -> None:
    first = invite_account("newbie@example.com")
    assert first == invite_account("newbie@example.com") and re.fullmatch(r"u-[0-9a-f]{16}", first)
    assert invite_account("other@example.com") != first
    assert "newbie" not in first and "example" not in first and "@" not in first
    with pytest.raises(UnicodeEncodeError):   # an address that is not ASCII never reaches here: the routes refuse it first
        invite_account("café@example.com")


# --- the registry ---------------------------------------------------------------------------------------------------------


def test_a_panel_person_is_known_to_the_authority_at_once_and_a_removed_one_is_gone() -> None:
    reg = registry(allow_entry())
    assert [m.email for m in reg.people()] == [OWNER] and reg.invites_enabled
    member = reg.add(invite("new@example.com"))
    account = invite_account("new@example.com")
    assert (member.source, member.account, member.user, member.invited_by) == ("panel", account, account, "u9")
    # the grant is the deploy file's `invite_grant`, through principal_for; their tenant is their own account
    assert (member.allowed.principal.tenant_id, member.allowed.principal.subject_id) == (account, account)
    assert member.allowed.principal.scopes == frozenset({"text.read"}) and member.allowed.operator is None
    assert reg.current("c1", account, account) == member.allowed.identity and reg["new@example.com"] is member.allowed
    reg.set_admin("new@example.com", True)
    operator = reg.current("c1", "c1", account)
    assert operator is not None and operator.principal.scopes == frozenset({"operator"}) and operator.client_staff is False
    assert (operator.principal.tenant_id, operator.principal.client_id) == ("c1", "c1")
    reg.set_admin("new@example.com", False)
    assert reg.current("c1", "c1", account) is None and reg.current("c1", account, account) is not None
    reg.remove("new@example.com")
    assert reg.current("c1", account, account) is None and "new@example.com" not in reg
    with pytest.raises(RegistryRefused) as gone:
        reg.remove("new@example.com")
    assert gone.value.code == "not_found"


def test_the_file_wins_over_a_panel_row_and_invites_off_load_and_add_nothing() -> None:
    reg = registry(allow_entry())
    reg.load([invite(OWNER, admin=True), invite("new@example.com")])
    assert reg.member(OWNER).source == "deployment" and reg.member(OWNER).admin is False, "the file wins"
    assert [m.email for m in reg.people()] == [OWNER, "new@example.com"]
    with pytest.raises(RegistryRefused) as same:
        reg.add(invite(OWNER))
    assert same.value.code == "exists"
    with pytest.raises(RegistryRefused) as again:
        reg.add(invite("new@example.com"))
    assert again.value.code == "exists"
    off = registry(allow_entry(), grant=None)
    assert off.invites_enabled is False
    off.load([invite("new@example.com")])   # rows with no grant to give: those people cannot sign in
    assert [m.email for m in off.people()] == [OWNER]
    with pytest.raises(RegistryRefused) as nope:
        off.add(invite("new@example.com"))
    assert nope.value.code == "invites_off"


def test_a_derived_account_that_meets_another_persons_principal_is_refused() -> None:
    clash = invite_account("new@example.com")
    reg = registry(allow_entry("file@example.com", clash, clash))   # a file person who already has that account and user
    with pytest.raises(RegistryRefused) as refused:
        reg.add(invite("new@example.com"))
    assert refused.value.code == "exists" and "new@example.com" not in reg


def test_a_reader_holds_a_whole_snapshot_never_half_of_a_change() -> None:
    reg = registry(allow_entry())
    before = reg._state
    reg.add(invite("new@example.com", admin=True))
    assert set(before.members) == {OWNER} and len(before.identities) == 1, "the reader's snapshot did not change"
    assert set(reg._state.members) == {OWNER, "new@example.com"} and len(reg._state.identities) == 3
    with pytest.raises(TypeError):
        reg["x@example.com"] = reg[OWNER]   # type: ignore[index]  # a read-only mapping: only the registry's own methods change it


def test_names_are_remembered_for_people_on_the_list_only_and_dropped_with_them() -> None:
    reg = registry(allow_entry())
    reg.note_name(OWNER, "Olive")
    reg.note_name("stranger@example.com", "Nobody")
    assert reg.name_of(OWNER) == "Olive" and reg.name_of("stranger@example.com") is None
    reg.add(invite("new@example.com"))
    reg.note_name("new@example.com", "Nina")
    reg.remove("new@example.com")
    assert reg.name_of("new@example.com") is None


# --- the admin principal's reach -------------------------------------------------------------------------------------------


def with_whoami(host: Setup) -> Setup:
    """Two probes on the host's app: one on the plain `bearer`, one on `admin_bearer` (an `/api/admin` route's dependency)."""
    def shown(principal: Principal) -> dict:
        return {"tenant": principal.tenant_id, "subject": principal.subject_id, "scopes": sorted(principal.scopes)}

    @host.app.get("/api/plain")
    async def plain(principal: Principal = Depends(bearer(host.auth))):
        return shown(principal)

    @host.app.get("/api/admin/probe")
    async def admin(principal: Principal = Depends(admin_bearer(host.auth))):
        return shown(principal)

    @host.app.post("/api/admin/probe-change")
    async def admin_change(principal: Principal = Depends(admin_bearer(host.auth))):
        return shown(principal)

    return host


def test_a_google_admin_is_the_operator_on_the_admin_dependency_only_and_a_plain_person_never() -> None:
    host = with_whoami(Setup(google_spec(allow_entry(admin=True), allow_entry("plain@example.com", "plain", "plain")),
                             tokens=(owner_token(),)))
    host.sign_in()
    own = {"tenant": "owner", "subject": "owner", "scopes": ["tasks.write", "text.read"]}
    assert host.client.get("/api/plain").json() == own, "everywhere else they keep their own principal"
    assert host.client.get("/api/whoami").json()["tenant"] == "owner"
    operator = host.client.get("/api/admin/probe").json()
    assert operator == {"tenant": "c1", "subject": "owner", "scopes": ["operator"]}, "account = the client id, scope operator"
    assert host.client.post("/api/admin/probe-change", headers={"Origin": "https://app.example.test"}).json() == operator
    assert host.client.post("/api/admin/probe-change").status_code == 401, "the Origin rule holds on admin routes too"
    plain = Setup(google_spec(allow_entry(admin=True), allow_entry("plain@example.com", "plain", "plain")))
    with_whoami(plain)
    plain.sign_in(email="plain@example.com")
    assert plain.client.get("/api/admin/probe").json() == {"tenant": "plain", "subject": "plain", "scopes": ["tasks.write", "text.read"]}


def test_the_token_path_is_unchanged_on_admin_routes() -> None:
    host = with_whoami(Setup(google_spec(allow_entry(admin=True)), tokens=(owner_token(),)))
    token = {"Authorization": "Bearer akt-owner-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4"}
    assert host.client.get("/api/admin/probe", headers=token).json() == host.client.get("/api/plain", headers=token).json()
    host.sign_in()
    # a header wins over the cookie, as before: the token's own principal, not the admin's
    assert host.client.get("/api/admin/probe", headers=token).json()["tenant"] == "owner"


def test_the_operator_identity_is_asked_for_only_by_the_admin_routers() -> None:
    """The ratchet: nothing outside the two admin routers (and the definition in api.py) asks the authenticator for the admin
    principal, so it cannot reach a route outside `/api/admin`."""
    asks = []
    for path in sorted((REPO / "agentogami").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for name, pattern in (("admin_bearer", r"admin_bearer\("), ("bearer(admin=True)", r"\bbearer\([^)]*admin=True"),
                              ("authenticate(admin=...)", r"authenticate\([^)]*admin=")):
            if re.search(pattern, text):
                asks.append((path.relative_to(REPO).as_posix(), name))
    assert asks == [("agentogami/hosts/admin_brain_skills.py", "authenticate(admin=...)"),   # SK-A3: the two writes also need the admin's own Google sign-in, on routes whose dependency is the admin router's `owner`
                    ("agentogami/hosts/admin_keys.py", "authenticate(admin=...)"),   # the provider keys' writes: the same person check, the same `owner`
                    ("agentogami/hosts/admin_routes.py", "admin_bearer"), ("agentogami/hosts/api.py", "admin_bearer"),
                    ("agentogami/hosts/api.py", "bearer(admin=True)"), ("agentogami/hosts/auth.py", "authenticate(admin=...)"),
                    ("agentogami/hosts/product_admin.py", "admin_bearer")], asks
    # SK-A3: `admin_brain_skills.py` mounts onto the admin router (no prefix of its own, so the loop below never reads it): the
    # `authenticate(admin=...)` entry above is the writes' extra person check, so every handler must take the admin router's own `owner`.
    brain_skills = (REPO / "agentogami" / "hosts" / "admin_brain_skills.py").read_text(encoding="utf-8")
    handlers = re.findall(r"@router\.\w+\([^)]*\)\s+async def \w+\(([^)]*)\)", brain_skills)
    assert len(handlers) == brain_skills.count("@router.") >= 5 and all("principal: owner" in each for each in handlers), handlers
    for name, least in (("admin_keys.py", 5), ("admin_routing.py", 4)):   # mounted the same way, the same rule
        text = (REPO / "agentogami" / "hosts" / name).read_text(encoding="utf-8")
        handlers = re.findall(r"@router\.\w+\([^)]*\)\s+async def \w+\(([^)]*)\)", text)
        assert len(handlers) == text.count("@router.") >= least and all("principal: owner" in each for each in handlers), (name, handlers)
    for path in sorted((REPO / "agentogami" / "hosts").glob("*.py")):   # and every router under /api/admin uses it
        text = path.read_text(encoding="utf-8")
        if 'prefix="/api/admin' in text:
            assert "admin_bearer(" in text and "bearer(authenticator))" not in text.replace("admin_bearer(authenticator))", ""), path


# --- the deploy-file fields -----------------------------------------------------------------------------------------------


def test_admin_and_invite_grant_are_additive_strict_and_refuse_operator() -> None:
    base = {"client_id": {"secret": "a"}, "client_secret": {"secret": "b"}, "public_origin": "https://app.example.test"}
    assert GoogleSpec.model_validate(base).invite_grant is None and GoogleSpec.model_validate({**base, "allow": [allow_entry()]}
                                                                                              ).allow[0].admin is False
    spec = GoogleSpec.model_validate({**base, "invite_grant": GRANT})
    assert (spec.invite_grant.scopes, spec.invite_grant.roles, spec.invite_grant.client_staff) == (("text.read",), ("client",), False)
    assert GoogleSpec.model_validate({**base, "invite_grant": {}}).invite_grant is not None, "an empty grant still switches inviting on"
    for bad in ({"scopes": ["operator"]}, {"roles": ["operator"]}, {"client_staff": "yes"}, {"client_staff": 1},
                {"surprise": 1}, {"scopes": "text.read"}):
        with pytest.raises(ValidationError):
            GoogleSpec.model_validate({**base, "invite_grant": bad})
    for bad in ("yes", 1, "true", None):
        with pytest.raises(ValidationError):
            GoogleAllowSpec.model_validate({**allow_entry(), "admin": bad})
    assert GoogleAllowSpec.model_validate({**allow_entry(), "admin": True}).admin is True


# --- review of the admin batch, round 1 ---------------------------------------------------------------------------------------


def test_the_person_id_is_the_same_for_every_source_and_never_the_address() -> None:
    from agentogami.hosts.identity_registry import person_id

    reg = registry(allow_entry())
    reg.add(invite("new@example.com"))
    for email in (OWNER, "new@example.com"):
        member = reg.member(email)
        assert member.id == person_id(email) == reg.member_by_id(member.id).id and re.fullmatch(r"[0-9a-f]{16}", member.id)
        assert email.split("@")[0] not in member.id
    assert reg.member_by_id("0" * 16) is None and reg.member_by_id(OWNER) is None
    assert invite_account("new@example.com") == "u-" + person_id("new@example.com")


def test_a_shadowed_row_is_kept_listed_logged_by_account_and_returns_as_a_listed_person(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    caplog.set_level(logging.WARNING)
    reg = registry(allow_entry())
    reg.load([invite(OWNER, admin=True), invite("new@example.com")])
    assert [row.email for row in reg.shadowed()] == [OWNER] and reg.shadowed_by_id(reg.member(OWNER).id).admin is True
    [warning] = [r.getMessage() for r in caplog.records if "shadowed" in r.getMessage()]
    assert invite_account(OWNER) in warning and OWNER not in warning and "example.com" not in warning
    assert reg.member(OWNER).admin is False and reg.current("c1", "c1", invite_account(OWNER)) is None, "it grants nothing"
    reg.drop_shadowed(OWNER)
    assert reg.shadowed() == []
    # the file entry goes away (a restart on a smaller file): the row is a normal, listed panel person again
    smaller = IdentityRegistry(google_spec(allow_entry("other@example.com", "o", "o"), invite_grant=GRANT), client_id="c1",
                               policy=PolicySpec())
    smaller.load([invite(OWNER, admin=True)])
    assert smaller.member(OWNER).source == "panel" and smaller.member(OWNER).admin is True and smaller.shadowed() == []


def test_an_admin_clash_with_a_token_or_an_entry_names_the_entries_and_no_address() -> None:
    from agentogami.hosts.auth import GoogleRefused
    from agentogami.kernel.compose import TokenSpec
    from agentogami.contracts import SecretRef

    token = TokenSpec(token=SecretRef(secret="t"), account="c1", user="owner", scopes=("text.read",), roles=("client",))
    with pytest.raises(GoogleRefused) as refused:
        IdentityRegistry(google_spec(allow_entry(admin=True)), client_id="c1", policy=PolicySpec(), tokens=[token])
    assert "identity.tokens[c1/owner]" in str(refused.value) and OWNER not in str(refused.value)
    assert IdentityRegistry(google_spec(allow_entry(admin=True)), client_id="c1", policy=PolicySpec(), tokens=[]) is not None
