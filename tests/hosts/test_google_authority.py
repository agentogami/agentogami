"""review of the merged batch, finding 1: the KERNEL's authority knows a person who signs in with Google alone.

`hosts/wiring.py` builds the composer's authority (dispatch admission, approvals, memory, skills, triggers, tasks, credentials,
recovery) beside the API's `Authenticator`. It once read `identity.tokens` only, so a Google-only person signed in and then
every tool call was refused ("requester is not currently authorized"). Both read one source with one precedence (`auth.authority_for`: the token table, then the registry of Google people).
These tests serve a real host on the example client with a Google allow entry and no token for the person.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from test_api import ALICE_TOKEN, OPS, TABLE, TOKENS, api_db, no_network, token_variable  # noqa: F401 (fixtures)
from wiring_harness import edit_yaml, copy_client, key_secrets, new_id, restored_imports, settings_for

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import PolicySpec, PrincipalKind, SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for, identity_of, token_identities
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose import GoogleAllowSpec
from agentogami.kernel.policy.consume import PolicyRefusal, current_requester
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.kernel.state.event_loop import run_async
from agentogami.testing.census.models import CensusTransport


ORIGIN = "http://127.0.0.1:8080"
RITA = {"email": "rita@example.com", "account": "t1", "user": "rita", "scopes": ["text.read"], "roles": [],
        "client_staff": False}
REVIEWER = {"email": "ravi@example.com", "account": "t1", "user": "ravi", "scopes": ["text.read"], "roles": ["reviewer"],
            "client_staff": True}


def google_client(tmp_path: Path) -> Path:
    """The example client: the API tests' token table, the and a Google allow list with two people who have
    NO token entry."""
    root = copy_client(tmp_path)
    section = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
               "public_origin": ORIGIN, "allow": [RITA, REVIEWER]}

    def edit(deploy):
        deploy.update(identity={"tokens": list(TABLE), "google": section})

    edit_yaml(root / "deploy" / "dev.yaml", edit)
    return root


def secrets():
    values = {token_variable(name): value for name, value in TOKENS.items()}
    values[variable_for(SecretRef(secret="google_client_id"))] = "authority-test-client.apps.googleusercontent.com"
    values[variable_for(SecretRef(secret="google_client_secret"))] = "GOCSPX-authority-test-secret-0001"
    return key_secrets(**values)


@asynccontextmanager
async def served(settings, root, model=None):
    transport = model if model is not None else CensusTransport("anthropic", [])
    async with httpx.AsyncClient(transport=transport) as http, bootstrap(settings, secrets=secrets()) as host:
        async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
            authenticator = await authenticator_for(kernel)
            app = create_app(kernel, authenticator)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                yield client, kernel, authenticator


def on_the_host(root: Path, scenario):
    with restored_imports():
        put_client_on_path(root)
        return run_async(scenario)


@pytest.mark.postgres
def test_the_kernels_authority_is_the_apis_view_for_every_token_and_allow_entry(api_db, tmp_path):
    root = google_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with served(settings, root) as (_client, kernel, authenticator):
            cid = kernel.host.settings.client_id
            people = [(entry["account"], entry["user"]) for entry in (*TABLE, RITA, REVIEWER)]
            # what the shared builders make, once per person, and what each of the two answers
            specs = {("t1", entry["user"]): GoogleAllowSpec.model_validate(entry) for entry in (RITA, REVIEWER)}
            expected = {(i.principal.tenant_id, i.principal.subject_id): i for i in token_identities(
                kernel.client.deploy.identity, client_id=cid, policy=kernel.spec.policy)}
            expected.update({who: identity_of(spec, client_id=cid, policy=kernel.spec.policy) for who, spec in specs.items()})
            return [(who, expected.get(who), await authenticator.current(cid, *who),
                     await kernel.composer._authority.current(cid, *who)) for who in people]

    for who, built, api_view, kernel_view in on_the_host(root, scenario()):
        assert api_view is not None, who
        assert kernel_view == api_view == built, who
    by_user = {who[1]: kernel_view for who, _built, _api, kernel_view in on_the_host(root, scenario())}
    assert by_user["ravi"].client_staff is True and by_user["ravi"].roles == frozenset({"reviewer"})
    assert by_user["rita"].client_staff is False and by_user["rita"].principal.kind is PrincipalKind.USER


@pytest.mark.postgres
def test_a_google_only_person_passes_the_admission_requester_check_and_a_stranger_does_not(api_db, tmp_path):
    """Dispatch admission of a write asks `current_requester(authority, run.principal, tool)` (kernel/dispatch/admission.py):
    "requester is not currently authorized" for a person the authority does not know. (A READ tool never asks, so the
    probe is the function itself, on the composer's own authority, with the run principal the API gives the person.)"""
    root = google_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    tool = SimpleNamespace(scopes=frozenset({"text.read"}))

    async def scenario():
        async with served(settings, root) as (_client, kernel, authenticator):
            cid = kernel.host.settings.client_id
            rita = (await authenticator.current(cid, "t1", "rita")).principal
            allowed = await current_requester(kernel.composer._authority, rita, tool)
            stranger = rita.model_copy(update={"subject_id": "nobody"})
            with pytest.raises(PolicyRefusal):
                await current_requester(kernel.composer._authority, stranger, tool)
            return allowed

    allowed = on_the_host(root, scenario())
    assert allowed.principal.subject_id == "rita"


@pytest.mark.postgres
def test_a_google_only_reviewers_approval_decision_gets_past_the_identity_check(api_db, tmp_path):
    """`ApprovalDecisions` is built on the composer's authority (the run's consume and every `testing` driver do the same);
    its first step is `_current`, which raises `NotFound("no eligible approval")` for a person the authority does not know."""
    root = google_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with served(settings, root) as (_client, kernel, authenticator):
            service = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=(), clock=None,
                                        approvals_decided=None)
            reviewer = (await authenticator.current(kernel.host.settings.client_id, "t1", "ravi")).principal
            return await service._current(reviewer)

    current = on_the_host(root, scenario())
    assert current.principal.subject_id == "ravi" and "reviewer" in current.roles


@pytest.mark.postgres
def test_the_kernels_authority_follows_the_panels_invites_admins_and_removals_exactly_as_the_apis_authenticator(api_db, tmp_path):
    """The panel's people are in the registry both readers share, so an invite, an admin flag and a removal reach the
    kernel's authority (dispatch admission, approvals, ...) and the API's authenticator at the same moment, with the identity
    the shared builder makes. (Operator: OPS is an operator of account t1, which is made the deployment's client id here.)"""
    from agentogami.hosts.auth import identity_of, operator_identity_of
    from agentogami.hosts.identity_registry import invite_account, person_id

    root = google_client(tmp_path)
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["identity"]["google"].update(
        invite_grant={"scopes": ["text.read"], "roles": [], "client_staff": True}))
    settings = dataclasses.replace(settings_for(api_db, tmp_path, root), client_id="t1")
    email = "panel.person@example.com"
    account = invite_account(email)

    async def scenario():
        async with served(settings, root) as (client, kernel, authenticator):
            cid, authority = kernel.host.settings.client_id, kernel.composer._authority
            assert authenticator.registry is kernel.identity and authority.registry is kernel.identity
            async with kernel.host.engine.begin() as conn:
                from sqlalchemy import text
                await conn.execute(text("DELETE FROM google_invites"))

            async def views():
                return {key: (await authenticator.current(cid, *key), await authority.current(cid, *key))
                        for key in ((account, account), (cid, account))}

            built = identity_of(GoogleAllowSpec(email=email, account=account, user=account, scopes=("text.read",),
                                                client_staff=True), client_id=cid, policy=kernel.spec.policy)
            operator = operator_identity_of(account, client_id=cid, policy=kernel.spec.policy)
            seen = {"before": await views()}
            made = await client.post("/api/admin/people", headers=OPS, json={"email": email, "plan": "trial", "admin": False})
            assert made.status_code == 201, made.text
            seen["invited"] = await views()
            assert (await client.patch(f"/api/admin/people/{person_id(email)}", headers=OPS, json={"admin": True})).status_code == 200
            seen["admin"] = await views()
            assert (await client.patch(f"/api/admin/people/{person_id(email)}", headers=OPS, json={"admin": False})).status_code == 200
            seen["demoted"] = await views()
            assert (await client.delete(f"/api/admin/people/{person_id(email)}", headers=OPS)).status_code == 204
            seen["removed"] = await views()
            return built, operator, seen, (account, cid)

    built, operator, seen, (account, cid) = on_the_host(root, scenario())
    person, as_operator = (account, account), (cid, account)
    for step, views in seen.items():
        for key, (api_view, kernel_view) in views.items():
            assert api_view == kernel_view, (step, key)   # the drift guard: the two readers never disagree
    assert seen["before"][person] == (None, None) and seen["before"][as_operator] == (None, None)
    assert seen["invited"][person][0] == built and seen["invited"][as_operator][0] is None
    assert seen["admin"][person][0] == built and seen["admin"][as_operator][0] == operator
    assert seen["demoted"][as_operator][0] is None and seen["demoted"][person][0] == built
    assert seen["removed"][person] == (None, None) and seen["removed"][as_operator] == (None, None)
    assert built.client_staff is True and "operator" in operator.principal.scopes


# --- one source, one precedence (review of the admin batch, finding 1) ---------------------------------------------------------

CID = "brain"
ROLES = {"roles": {"operator": ["operator"], "client": ["text.read"]}}
G = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
     "public_origin": "https://app.example.test"}


def _identity(tokens, allow, grant=None):
    from agentogami.kernel.compose import IdentitySpec
    google = {**G, "allow": allow, **({} if grant is None else {"invite_grant": grant})}
    return IdentitySpec.model_validate({"tokens": tokens, "google": google})


def _token(name, account, user, *, scopes=("text.read",), roles=("client",), **more):
    return {"token": {"secret": name}, "account": account, "user": user, "scopes": list(scopes), "roles": list(roles), **more}


def _entry(email, account, user, **more):
    return {"email": email, "account": account, "user": user, "scopes": ["text.read"], "roles": ["client"], **more}


def _secrets():
    from test_google_signin import _Secrets
    return _Secrets(client_token="akt-client-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4", owner_token="akt-owner-0b9d7c6e5a4f6f1c0e9d2b7a4c58a1e3")


# The reviewer's three configs: each gives one key `(brain, brain, <user>)` two different answers.
CLASHES = {
    "token and an admin": (
        [_token("client_token", CID, "client")], [_entry("a@example.com", "acc-a", "client", admin=True)]),
    "operator token and an admin": (
        [_token("owner_token", CID, "owner", scopes=("operator", "text.read"), roles=("operator", "client"), client_staff=True)],
        [_entry("o@example.com", "owner-acc", "owner", admin=True)]),
    "two allow entries": (
        [], [_entry("p@example.com", CID, "x"), _entry("a@example.com", "other", "x", admin=True)]),
}


@pytest.mark.parametrize("name", list(CLASHES))
def test_an_admin_whose_operator_key_is_anothers_with_a_different_grant_is_refused_at_start_by_both_readers(name):
    import asyncio

    from agentogami.hosts.auth import Authenticator, GoogleRefused
    from agentogami.hosts.identity_registry import open_registry

    tokens, allow = CLASHES[name]
    identity, policy = _identity(tokens, allow), PolicySpec.model_validate(ROLES)
    with pytest.raises(GoogleRefused) as api:   # the API's authenticator
        asyncio.run(Authenticator.resolve(identity.tokens, secrets=_secrets(), client_id=CID, policy=policy,
                                          google=identity.google))
    with pytest.raises(GoogleRefused) as kernel:   # the kernel's registry (wiring.open_kernel)
        asyncio.run(open_registry(None, identity, client_id=CID, policy=policy))
    for refused in (api, kernel):
        assert "example.com" not in str(refused.value), "the start-up message names the entry, never an email"
        assert "identity.google.allow[" in str(refused.value) and "another grant" in str(refused.value)


def test_an_admin_with_the_same_grant_as_the_token_is_one_person_and_the_two_readers_agree():
    import asyncio

    from agentogami.hosts.auth import Authenticator, authority_for
    from agentogami.hosts.identity_registry import open_registry

    operator = _token("owner_token", CID, "owner", scopes=("operator",), roles=("operator",))
    identity = _identity([operator, _token("client_token", "other", "client")],
                         [_entry("o@example.com", "owner-acc", "owner", admin=True),
                          _entry("a@example.com", "acc-a", "client", admin=True)])   # same user as a token, another account: no clash
    policy = PolicySpec.model_validate(ROLES)

    async def scenario():
        api = await Authenticator.resolve(identity.tokens, secrets=_secrets(), client_id=CID, policy=policy, google=identity.google)
        kernel = authority_for(identity, client_id=CID, policy=policy,
                               registry=await open_registry(None, identity, client_id=CID, policy=policy))
        keys = [(CID, CID, "owner"), (CID, "owner-acc", "owner"), (CID, CID, "client"), (CID, "acc-a", "client"),
                (CID, "other", "client"), (CID, "nobody", "x")]
        return [(key, await api.current(*key), await kernel.current(*key)) for key in keys]

    for key, api_view, kernel_view in asyncio.run(scenario()):
        assert api_view == kernel_view, key
        assert (api_view is None) == (key[1] == "nobody"), key
    seen = {key: view for key, view, _ in asyncio.run(scenario())}
    assert seen[(CID, CID, "owner")].roles == frozenset({"operator"}) and seen[(CID, CID, "owner")].client_staff is False
    assert seen[(CID, CID, "client")].roles == frozenset({"operator"}), "the Google admin of user `client` acts as the operator"


def test_the_kernels_authority_holds_the_token_table_only_and_asks_the_registry_for_everyone_else():
    from agentogami.hosts.auth import authority_for, token_identities
    from agentogami.hosts.identity_registry import IdentityRegistry

    identity = _identity([_token("client_token", "other", "client")], [_entry("a@example.com", "acc-a", "u", admin=True)])
    policy = PolicySpec.model_validate(ROLES)
    registry = IdentityRegistry(identity.google, client_id=CID, policy=policy, tokens=identity.tokens)
    kernel = authority_for(identity, client_id=CID, policy=policy, registry=registry)
    assert set(kernel._identities) == {(CID, "other", "client")} and kernel.registry is registry
    assert [i.principal.tenant_id for i in token_identities(identity, client_id=CID, policy=policy)] == ["other"]


def test_an_invite_whose_principal_is_a_tokens_is_refused_because_the_token_answers_first():
    from agentogami.hosts.identity_registry import IdentityRegistry, RegistryRefused, invite_account
    from agentogami.kernel.policy.google_invites import Invite
    from datetime import datetime, timezone

    email = "new@example.com"
    clash = invite_account(email)
    identity = _identity([_token("client_token", clash, clash)], [], grant={"scopes": ["text.read"], "roles": ["client"]})
    registry = IdentityRegistry(identity.google, client_id=CID, policy=PolicySpec.model_validate(ROLES), tokens=identity.tokens)
    with pytest.raises(RegistryRefused) as refused:
        registry.add(Invite(email, clash, False, "u9", datetime(2026, 10, 29, tzinfo=timezone.utc)))
    assert refused.value.code == "exists" and email not in registry
