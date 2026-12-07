"""phase 1: the agent's side of the developer gateway (hosts/developer_gateway.py), on the real served host and Postgres.

The platform's proxy is not here (tests/hosts/test_agent_gateway.py); these tests ARE the proxy: they present the two headers it
presents. Attack-asserting: a forged assertion is a 401 that never falls through to another way in; the assertion reaches three calls
and nothing else; the key's principal is the public visitor's grant with no roles, never staff, and cannot decide an approval; the
API's authenticator and the kernel's authority answer the same for a key (the drift guard); an internal agent refuses it; the
agent's limits are per key, not per the proxy's one address."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from delivery_harness import delivery_client, serving_delivery, widget_block, working
from test_api import ALICE, api_db, fetch, no_network, on_the_host  # noqa: F401 (fixtures)
from wiring_harness import settings_for

from agentogami.contracts import EffectClass, PolicySpec, PrincipalKind
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.hosts.auth import TokenRefused, Unauthorized
from agentogami.hosts.delivery_widget import widget_identity
from agentogami.hosts.developer_gateway import (DIGEST_VAR, GATEWAY_HEADER, GatewayDigestRefused, SUBJECT_PREFIX, DeveloperGateway,
                                              allowed_call)
from agentogami.hosts.wiring import DEVELOPER_GATEWAY_DIGEST_VAR
from agentogami.kernel.policy.decisions import ApprovalDecisions
from agentogami.testing.census.models import Text

GSECRET = "gateway-secret-for-ws-0123456789abcdef0123456789abcdef0123456789abcdef01"
DIGEST = hashlib.sha256(GSECRET.encode()).hexdigest()
KEY1, KEY2 = "0123456789ab", "ba9876543210"
BODY = {"model": "m", "messages": [{"role": "user", "content": "hello from a developer"}]}


def asserted(key_id: str = KEY1, secret: str = GSECRET) -> dict[str, str]:
    return {"X-Agentogami-Gateway": secret, "X-Agentogami-Key": key_id}


pytestmark = pytest.mark.postgres


def serve(api_db, tmp_path, monkeypatch, *, digest: str | None = DIGEST, **client):
    monkeypatch.delenv(DEVELOPER_GATEWAY_DIGEST_VAR, raising=False)
    if digest is not None:
        monkeypatch.setenv(DEVELOPER_GATEWAY_DIGEST_VAR, digest)
    root = delivery_client(tmp_path, **client)
    return root, settings_for(api_db, tmp_path, root)


# ---- the assertion ------------------------------------------------------------------------------------------------------


def test_a_verified_assertion_is_the_keys_own_principal_and_each_key_has_its_own_runs(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("answer one"), Text("answer two")]) as api:
            async with working(api.kernel):
                seen = {"models": await api.client.get("/v1/models", headers=asserted())}
                seen["one"] = await api.client.post("/v1/chat/completions", headers=asserted(KEY1), json=BODY)
                seen["two"] = await api.client.post("/v1/chat/completions", headers=asserted(KEY2), json=BODY)
                run_one, run_two = (seen[k].headers["x-agentogami-run-id"] for k in ("one", "two"))
                seen["own"] = await api.client.get(f"/api/runs/{run_one}", headers=asserted(KEY1))
                seen["theirs"] = await api.client.get(f"/api/runs/{run_one}", headers=asserted(KEY2))
                seen["ops_view_of_one"] = await api.client.get(f"/api/runs/{run_two}", headers=asserted(KEY1))
            cid = api.kernel.host.settings.client_id
            seen["runs"] = await fetch(api.host, "SELECT principal->>'subject_id' AS subject, principal->>'tenant_id' AS tenant, "
                                       "session_id FROM runs WHERE client_id = :c ORDER BY created_at", c=cid)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["models"].status_code == 200 and seen["one"].status_code == 200 and seen["two"].status_code == 200
    assert seen["one"].json()["choices"][0]["message"]["content"] == "answer one"
    assert [(r["subject"], r["tenant"]) for r in seen["runs"]] == [(SUBJECT_PREFIX + KEY1, "t1"), (SUBJECT_PREFIX + KEY2, "t1")]
    assert seen["runs"][0]["session_id"] != seen["runs"][1]["session_id"], "the same words from two keys are two conversations"
    assert seen["own"].status_code == 200 and seen["own"].json()["status"] == "completed"
    assert seen["theirs"].status_code == 404 and seen["ops_view_of_one"].status_code == 404, "a key meets only its own runs"


@pytest.mark.parametrize("forged", [
    {"X-Agentogami-Gateway": "wrong-secret", "X-Agentogami-Key": KEY1},
    {"X-Agentogami-Gateway": DIGEST, "X-Agentogami-Key": KEY1},            # the digest the agent holds is not the secret
    {"X-Agentogami-Gateway": "", "X-Agentogami-Key": KEY1},
    {"X-Agentogami-Gateway": GSECRET},                                        # no key id
    {"X-Agentogami-Gateway": GSECRET, "X-Agentogami-Key": ""},
    {"X-Agentogami-Gateway": GSECRET, "X-Agentogami-Key": "0123456789a"},     # 11
    {"X-Agentogami-Gateway": GSECRET, "X-Agentogami-Key": "0123456789abc"},   # 13
    {"X-Agentogami-Gateway": GSECRET, "X-Agentogami-Key": "0123456789AB"},    # upper case
    {"X-Agentogami-Gateway": GSECRET, "X-Agentogami-Key": "0123456789zz"},
    {"X-Agentogami-Gateway": GSECRET, "X-Agentogami-Key": "../../etc/pa"},
    {"X-Agentogami-Key": KEY1},                                               # the key id alone proves nothing
])
def test_a_forged_assertion_is_401_starts_nothing_and_never_falls_through_to_a_real_token(api_db, tmp_path, monkeypatch, forged):
    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("x")]) as api:
            seen = {"forged": await api.client.post("/v1/chat/completions", headers=forged, json=BODY),
                    "models": await api.client.get("/v1/models", headers=forged),
                    # a forged assertion beside a real staff token is judged by the assertion alone: no fall-through
                    "with_token": await api.client.get("/v1/models", headers={**forged, **ALICE}) if GATEWAY_HEADER in
                    {name.lower() for name in forged} else None}
            seen["runs"] = await fetch(api.host, "SELECT run_id FROM runs WHERE client_id = :c", c=api.kernel.host.settings.client_id)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["forged"].status_code == 401 and seen["models"].status_code == 401 and seen["runs"] == []
    if seen["with_token"] is not None:
        assert seen["with_token"].status_code == 401, "the header is present, so only the gateway may judge the request"
    else:
        assert True      # the key id alone is not a gateway request: it is an ordinary request with no token (also 401 above)


def test_the_assertion_reaches_the_three_calls_the_platform_forwards_and_nothing_else(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch)
    others = [("GET", "/api/runs/x/events"), ("POST", "/api/runs/x/cancel"), ("POST", "/api/runs/x/resume"), ("GET", "/api/runs/x/inspect"),
              ("POST", "/api/runs"), ("GET", "/api/approvals"), ("GET", "/api/conversations"), ("POST", "/v1/feedback"),
              ("GET", "/api/tasks"), ("GET", "/api/policy"), ("GET", "/api/runs/"), ("GET", "/api/runs/a/b"),
              ("POST", "/v1/models"), ("GET", "/v1/chat/completions"), ("DELETE", "/api/runs/x")]

    async def scenario():
        async with serving_delivery(settings, root) as api:
            return [(method, path, (await api.client.request(method, path, headers=asserted(), json={})).status_code)
                    for method, path in others]

    for method, path, status in on_the_host(root, scenario()):
        assert status in (401, 404, 405), (method, path, status)
        assert status != 200
    assert [allowed_call(m, p) for m, p in (("GET", "/v1/models"), ("POST", "/v1/chat/completions"), ("GET", "/api/runs/run_1-a"),
                                            ("GET", "/api/runs/x/events"), ("POST", "/api/runs/x"), ("GET", "/api/runs/"),
                                            ("GET", "/api/runs/a/b"), ("GET", "/api/runs/x y"))] == [True, True, True, False, False,
                                                                                                    False, False, False]


def test_without_the_digest_in_the_environment_the_headers_mean_nothing(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch, digest=None)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            return (await api.client.get("/v1/models", headers=asserted())).status_code, \
                (await api.client.get("/v1/models", headers={**asserted(), **ALICE})).status_code, api.kernel.developer_gateway

    assert on_the_host(root, scenario()) == (401, 200, None)


# ---- who the key is ---------------------------------------------------------------------------------------------------------


def test_the_key_is_the_public_visitors_grant_with_no_roles_never_staff_and_decides_no_approval(api_db, tmp_path, monkeypatch):
    memory = widget_block(scopes=["text.read", "knowledge.read", "memory.read", "memory.write"])
    root, settings = serve(api_db, tmp_path, monkeypatch, widget=memory)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            kernel = api.kernel
            gateway = kernel.developer_gateway
            cid = kernel.host.settings.client_id
            from agentogami.hosts.auth import authenticator_for
            auth = await authenticator_for(kernel)
            who = await auth.current(cid, "t1", SUBJECT_PREFIX + KEY1)
            visitor = widget_identity(cid, gateway._widget, kernel.spec.policy, "t1", "widget-visitor:abc")
            user = widget_identity(cid, gateway._widget, kernel.spec.policy, "t1", "widget-user:42")
            service = ApprovalDecisions(kernel.host.units, kernel.composer._authority, clock=None, approvals_decided=None,
                                        tools=[SimpleNamespace(name="write_it", version="1", scopes=frozenset())])
            known = await service._current(who.principal)
            # A card that wants a reviewer holding the role `client`, requested by this very key (so the requester check passes):
            # the key is a known identity, and still not an eligible reviewer.
            operation = SimpleNamespace(effect=EffectClass.WRITE_UNSAFE, preconditions={}, tool="write_it", tool_version="1",
                                        reason="approval")
            run = SimpleNamespace(client_id=cid, tenant_id="t1", principal=who.principal, parent_run_id=None)
            rule = SimpleNamespace(count=1, subject_id=None, roles=frozenset({"client"}), not_requester=False)
            approval = SimpleNamespace(op_id="op", requested_by=who.principal.subject_id, reviewers=rule)
            try:
                await service._eligible(None, approval, who.principal, loaded=(operation, run))
                decided = True
            except Exception as refusal:     # NotFound("no eligible approval")
                decided = type(refusal).__name__
            # and the same card is eligible for a reviewer who does hold the role (the check itself is live)
            reviewer = CurrentIdentity(who.principal, frozenset({"client"}), False)
            service.authority = SimpleNamespace(current=lambda *_: _as_future(reviewer))
            eligible = await service._eligible(None, approval, who.principal, loaded=(operation, run))
            return who, visitor, user, decided, known, eligible

    who, visitor, user, decided, known, eligible = on_the_host(root, scenario())
    assert who is not None and who.client_staff is False and who.roles == frozenset()
    assert who.principal.kind is PrincipalKind.USER and who.principal.subject_id == SUBJECT_PREFIX + KEY1
    assert who.principal.scopes == visitor.principal.scopes == frozenset({"text.read", "knowledge.read"}), \
        "exactly the anonymous visitor's grant"
    assert {"memory.read", "memory.write"} <= user.principal.scopes, "a signed-in person has memory; a key does not"
    assert not ({"operator", "credentials.write", "tasks.write", "schedules.write", "workspace.build"} & who.principal.scopes)
    assert known.principal == who.principal
    assert decided == "NotFound", "an approval is staff's alone: the key is not an eligible reviewer"
    assert eligible is not None, "(the same card is eligible for a holder of the role: the check is live)"


def test_the_apis_authenticator_and_the_kernels_authority_agree_on_a_key_the_drift_guard(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            from agentogami.hosts.auth import authenticator_for
            kernel = api.kernel
            auth = await authenticator_for(kernel)
            cid = kernel.host.settings.client_id
            subjects = [SUBJECT_PREFIX + KEY1, SUBJECT_PREFIX + KEY2, SUBJECT_PREFIX + "0" * 11, SUBJECT_PREFIX + "G" * 12, SUBJECT_PREFIX,
                        "developer-key", "widget-visitor:abc", "widget-user:7", "alice", "ops"]
            answers = [(subject, tenant, await auth.current(cid, tenant, subject), await kernel.composer._authority.current(cid, tenant, subject))
                       for subject in subjects for tenant in ("t1", "t2", "*")]
            other_client = (await auth.current("another-client", "t1", SUBJECT_PREFIX + KEY1),
                            await kernel.composer._authority.current("another-client", "t1", SUBJECT_PREFIX + KEY1))
            return answers, other_client, auth._dynamic is kernel.dynamic_identity, kernel.composer._authority._dynamic is kernel.dynamic_identity, \
                kernel.developer_gateway.identity(cid, "t1", SUBJECT_PREFIX + KEY1)

    answers, other_client, api_shares, authority_shares, built = on_the_host(root, scenario())
    assert api_shares and authority_shares and built is not None, "one shared `dynamic` source, built once"
    for subject, tenant, api_view, kernel_view in answers:
        assert api_view == kernel_view, (subject, tenant)
        if tenant == "t1" and subject in (SUBJECT_PREFIX + KEY1, SUBJECT_PREFIX + KEY2):
            assert api_view is not None and api_view.client_staff is False
        elif subject.startswith(SUBJECT_PREFIX) or subject in ("widget-visitor:abc", "widget-user:7") or tenant != "t1":
            assert api_view is None or subject.startswith("widget-"), (subject, tenant)
    assert other_client == (None, None), "another client's key is nobody here"
    assert [view for subject, tenant, view, _ in answers if subject.endswith("0" * 11) or subject.endswith("G" * 12)] == [None] * 6


# ---- the limits, the settings --------------------------------------------------------------------------------------------


def test_an_internal_agent_refuses_the_assertion_even_with_the_digest_set(api_db, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    root, settings = serve(api_db, tmp_path, monkeypatch, widget=False, audience="internal")

    async def scenario():
        async with serving_delivery(settings, root) as api:
            return (await api.client.get("/v1/models", headers=asserted())).status_code, api.kernel.developer_gateway

    refused, gateway = on_the_host(root, scenario())
    assert (refused, gateway) == (401, None), "no key reaches an internal agent"
    assert any(DIGEST_VAR in record.getMessage() for record in caplog.records)


def test_a_customer_agent_without_the_chat_channel_has_no_gateway(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch, widget=False)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            return (await api.client.get("/v1/models", headers=asserted())).status_code, api.kernel.developer_gateway

    assert on_the_host(root, scenario()) == (401, None)


def test_the_agents_limits_are_per_key_not_per_the_proxys_one_address(api_db, tmp_path, monkeypatch):
    root, settings = serve(api_db, tmp_path, monkeypatch, limits={"session": 10_000, "messages": 10_000, "completions": 2, "feedback": 30})

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("a"), Text("b"), Text("c"), Text("d")]) as api:
            async with working(api.kernel):
                one = [(await api.client.post("/v1/chat/completions", headers=asserted(KEY1), json=BODY)).status_code for _ in range(3)]
                two = (await api.client.post("/v1/chat/completions", headers=asserted(KEY2), json=BODY)).status_code
                # a request that only CLAIMS a key (the wrong secret) is limited under its address, never under the key
                forged = [(await api.client.post("/v1/chat/completions", headers=asserted(KEY2, "wrong"), json=BODY)).status_code
                          for _ in range(3)]
                staff = (await api.client.post("/v1/chat/completions", headers=ALICE, json=BODY)).status_code
                two_again = (await api.client.post("/v1/chat/completions", headers=asserted(KEY2), json=BODY)).status_code
            hits = api.app.state.delivery_limiter._by_kind["completions"]._hits
            return one, two, forged, staff, two_again, {name: len(times) for name, times in hits.items()}

    one, two, forged, staff, two_again, buckets = on_the_host(root, scenario())
    assert one == [200, 200, 429] and two == 200, "key one is out of runs; key two is not"
    assert forged == [401, 401, 429] and staff == 429, "a claim that does not verify is limited under the address it came from"
    assert two_again == 200, "and it never used up key two's own allowance"
    assert buckets[f"gw:{KEY1}"] == 2 and buckets[f"gw:{KEY2}"] == 2
    assert sorted(name for name in buckets if not name.startswith("gw:")) == ["127.0.0.1"], "only the unverified ones are under an address"


def test_a_visitor_through_the_platform_is_limited_under_the_visitors_own_address_never_the_proxys(api_db, tmp_path, monkeypatch):
    """The platform's gateway forwards a public chat's widget calls with the agent's own secret and the visitor's address
    (`X-Agentogami-Visitor`). Without it every visitor of the agent would share the proxy's one address: ten sessions a minute for
    everyone. The address counts only beside the secret that verifies; alone, or with a wrong secret, it is a header like any other."""
    from delivery_harness import PUBLIC_KEY, SITE
    root, settings = serve(api_db, tmp_path, monkeypatch, limits={"session": 2, "messages": 10_000, "completions": 10_000,
                                                                   "feedback": 30})

    def visitor(address: str, secret: str | None = GSECRET) -> dict[str, str]:
        return {"Origin": SITE, "X-Agentogami-Visitor": address, **({} if secret is None else {"X-Agentogami-Gateway": secret})}

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            async def session(headers):
                return (await api.client.post("/widget/v1/session", headers=headers, json={"public_key": PUBLIC_KEY})).status_code
            first = [await session(visitor("198.51.100.7")) for _ in range(3)]
            second = await session(visitor("198.51.100.8"))
            forged = [await session(visitor("198.51.100.9", "wrong")) for _ in range(2)]
            claimed = await session(visitor("198.51.100.10", None))
            nonsense = await session(visitor("not an address"))
            hits = api.app.state.delivery_limiter._by_kind["session"]._hits
            return first, second, forged, claimed, nonsense, {name: len(times) for name, times in hits.items()}

    first, second, forged, claimed, nonsense, buckets = on_the_host(root, scenario())
    assert first == [201, 201, 429] and second == 201, "each visitor has the agent's own allowance"
    assert forged == [201, 201] and claimed == 429 and nonsense == 429, "a claim that does not verify is the connection's address"
    assert buckets == {"gwv:198.51.100.7": 2, "gwv:198.51.100.8": 1, "127.0.0.1": 2}


# ---- units -------------------------------------------------------------------------------------------------------------------


async def _as_future(value):
    return value


def policy() -> PolicySpec:
    return PolicySpec.model_validate({})


class Headers(dict):
    def __contains__(self, name):
        return name.lower() in {key.lower() for key in self}

    def get(self, name, default=None):
        return {key.lower(): value for key, value in self.items()}.get(name.lower(), default)


class Req:
    def __init__(self, headers, method="GET", path="/v1/models"):
        from types import SimpleNamespace
        self.headers, self.method, self.url = Headers(headers), method, SimpleNamespace(path=path)


def gateway() -> DeveloperGateway:
    return DeveloperGateway(DIGEST, client_id="c1", widget=widget_block_config(), policy=policy())


def widget_block_config():
    from agentogami.hosts.delivery import WidgetConfig
    return WidgetConfig.model_validate({**widget_block(), "scopes": ["text.read", "memory.read"]})


def test_the_digest_must_be_a_sha256_and_the_environment_alone_never_enables_an_internal_agent():
    with pytest.raises(GatewayDigestRefused) as refused:
        DeveloperGateway("not-a-digest", client_id="c1", widget=widget_block_config(), policy=policy())
    assert "not-a-digest" not in str(refused.value) and DIGEST_VAR in str(refused.value)
    for bad in (DIGEST.upper(), DIGEST[:-1], DIGEST + "0", ""):
        if bad:
            with pytest.raises(GatewayDigestRefused):
                DeveloperGateway(bad, client_id="c1", widget=widget_block_config(), policy=policy())
    env = {DIGEST_VAR: DIGEST}
    assert DeveloperGateway.from_environment({}, client_id="c1", widget=widget_block_config(), audience="customer", policy=policy()) is None
    assert DeveloperGateway.from_environment(env, client_id="c1", widget=widget_block_config(), audience="internal", policy=policy()) is None
    assert DeveloperGateway.from_environment(env, client_id="c1", widget=None, audience="customer", policy=policy()) is None
    assert DeveloperGateway.from_environment(env, client_id="c1", widget=widget_block_config(), audience="customer",
                                             policy=policy()) is not None


def test_verification_is_the_secrets_sha256_and_a_twelve_hex_key_id_and_the_limiter_key_needs_both():
    guard = gateway()
    good = Req(asserted())
    assert guard.limiter_key(good) == f"gw:{KEY1}" and guard.authenticate(good).subject_id == SUBJECT_PREFIX + KEY1
    for headers in (asserted(secret="x"), asserted(secret=DIGEST), asserted(key_id="short"), {"X-Agentogami-Key": KEY1},
                    {"X-Agentogami-Gateway": GSECRET}):
        assert guard.limiter_key(Req(headers)) is None
        with pytest.raises(Unauthorized):
            guard.authenticate(Req(headers))
    with pytest.raises(Unauthorized):
        guard.authenticate(Req(asserted(), path="/api/approvals"))
    with pytest.raises(Unauthorized):
        guard.authenticate(Req(asserted(), method="POST", path="/v1/models"))
    assert guard.present(Req({"x-agentogami-gateway": ""})) and not guard.present(Req({"X-Agentogami-Key": KEY1}))
    assert DIGEST not in repr(guard) and GSECRET not in repr(guard)


def test_no_token_or_person_may_have_the_keys_subject_prefix(tmp_path):
    from agentogami.hosts.auth import Authenticator
    from agentogami.kernel.compose import TokenSpec
    from agentogami.contracts import SecretRef, SecretResolver

    token = TokenSpec.model_validate({"token": {"secret": "t"}, "account": "t1", "user": SUBJECT_PREFIX + KEY1, "scopes": ["text.read"],
                                      "roles": []})

    async def go():
        class Resolver:
            async def resolve(self, ref):
                from agentogami.contracts import Secret
                return Secret("a-long-enough-token-value-0123456789")

        return await Authenticator.resolve([token], secrets=Resolver(), client_id="c1", policy=policy())

    import asyncio
    with pytest.raises(TokenRefused) as refused:
        asyncio.run(go())
    assert SUBJECT_PREFIX in str(refused.value) and "a-long-enough" not in str(refused.value)


def test_a_refused_run_read_through_a_key_is_the_fixed_sentence_never_the_text_the_model_held(api_db, tmp_path, monkeypatch):
    """Root decision on the handoff's open question 1: `GET /v1/runs/<id>` says what `/v1/chat/completions` says."""
    from test_api import OPS
    from test_delivery_content_filter import ENGLISH, filtered, working as tolerant_working

    root, settings = serve(api_db, tmp_path, monkeypatch)
    held = "PARTIAL-TEXT-THE-MODEL-HELD-BEFORE-THE-FILTER"

    async def scenario():
        async with serving_delivery(settings, root, replies=[filtered(), Text("a fine answer")]) as api:
            seen = {}
            async with tolerant_working(api.kernel):
                refused = await api.client.post("/v1/chat/completions", headers=asserted(KEY1), json=BODY)
                seen["chat"] = refused
                run_id = refused.headers["x-agentogami-run-id"]
                async with api.host.engine.begin() as connection:     # the run keeps text the filter cut short
                    await connection.execute(text("UPDATE runs SET result = to_jsonb(CAST(:t AS text)) WHERE run_id = :r"),
                                             {"t": held, "r": run_id})
                seen["key"] = await api.client.get(f"/api/runs/{run_id}", headers=asserted(KEY1))
                seen["operator"] = await api.client.get(f"/api/runs/{run_id}", headers=OPS)
                fine = await api.client.post("/v1/chat/completions", headers=asserted(KEY1),
                                             json={"model": "m", "messages": [{"role": "user", "content": "another question"}]})
                seen["fine"] = await api.client.get(f"/api/runs/{fine.headers['x-agentogami-run-id']}", headers=asserted(KEY1))
            return seen

    seen = on_the_host(root, scenario())
    assert seen["chat"].json()["choices"][0]["message"]["content"] == ENGLISH
    key = seen["key"]
    assert key.status_code == 200 and held not in key.text
    body = key.json()
    assert body["status"] == "failed" and body["output"] == ENGLISH and body["partial"] == ENGLISH
    assert body["x_agentogami"] == {"run_id": body["run_id"], "status": "failed", "refused": "content_filter"}
    assert held in seen["operator"].text, "the record itself is unchanged: only a key's reading of it is the sentence"
    assert "x_agentogami" not in seen["operator"].json()
    fine = seen["fine"].json()
    assert fine["status"] == "completed" and fine["output"] == "a fine answer" and "x_agentogami" not in fine, "other runs are as they were"


def test_a_run_read_through_a_key_is_told_as_the_chat_endpoint_tells_it_no_half_text_no_cost(api_db, tmp_path, monkeypatch):
    """Review finding 8: `delivery_openai._outcome`'s rules on `GET /api/runs/<id>` for a developer subject."""
    from test_api import OPS

    from agentogami.hosts.delivery_openai import WAITING_TEXT

    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("the full answer")]) as api:
            async with working(api.kernel):
                made = await api.client.post("/v1/chat/completions", headers=asserted(KEY1), json=BODY)
            run_id = made.headers["x-agentogami-run-id"]
            seen = {}
            for status in ("completed", "waiting_approval", "failed", "cancelled"):
                async with api.host.engine.begin() as connection:
                    await connection.execute(text("UPDATE runs SET status = :s WHERE run_id = :r"), {"s": status, "r": run_id})
                seen[status] = (await api.client.get(f"/api/runs/{run_id}", headers=asserted(KEY1))).json()
                seen[status + "-operator"] = (await api.client.get(f"/api/runs/{run_id}", headers=OPS)).json()
            return seen

    seen = on_the_host(root, scenario())
    assert seen["completed"]["output"] == "the full answer" and seen["completed"]["status"] == "completed"
    assert seen["waiting_approval"]["output"] == WAITING_TEXT and seen["waiting_approval"]["partial"] is None
    for status in ("failed", "cancelled"):
        assert seen[status]["status"] == status and seen[status]["output"] is None and seen[status]["partial"] is None, status
        assert "the full answer" not in json.dumps(seen[status]), "a failed or cancelled run shows no half-written text"
    for status in ("completed", "waiting_approval", "failed", "cancelled"):
        assert "usage" not in seen[status], f"{status}: a cost is not a developer's"
        assert "usage" in seen[status + "-operator"], "the record itself still has it (the operator reads it whole)"
    assert seen["failed-operator"]["partial"] == "the full answer", "only a key's reading is told this way"


def test_an_idempotency_key_is_the_keys_own_and_a_run_that_waits_for_approval_is_told_so_through_a_key(api_db, tmp_path, monkeypatch):
    """Review finding 10: the same `Idempotency-Key` from two keys is two runs; a pending approval on /v1 through a key."""
    from agentogami.hosts.delivery_openai import WAITING_TEXT

    root, settings = serve(api_db, tmp_path, monkeypatch)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("for one"), Text("for two")]) as api:
            same = {"Idempotency-Key": "the-same-idempotency-key"}
            async with working(api.kernel):
                one = await api.client.post("/v1/chat/completions", headers={**asserted(KEY1), **same}, json=BODY)
                two = await api.client.post("/v1/chat/completions", headers={**asserted(KEY2), **same}, json=BODY)
                replay = await api.client.post("/v1/chat/completions", headers={**asserted(KEY1), **same}, json=BODY)
            runs = await fetch(api.host, "SELECT principal->>'subject_id' AS subject FROM runs WHERE client_id = :c ORDER BY created_at",
                               c=api.kernel.host.settings.client_id)
            return one, two, replay, runs

    one, two, replay, runs = on_the_host(root, scenario())
    ids = [r.headers["x-agentogami-run-id"] for r in (one, two, replay)]
    assert ids[0] != ids[1], "another key's run, though the Idempotency-Key is the same"
    assert ids[2] == ids[0] and replay.json()["choices"][0]["message"]["content"] == "for one", "the same key replays its own run"
    assert sorted(r["subject"] for r in runs) == [SUBJECT_PREFIX + KEY1, SUBJECT_PREFIX + KEY2], "two runs, no third"

    async def waiting():
        async with serving_delivery(settings, root, replies=[]) as api:
            async def park_it():
                import asyncio
                for _ in range(200):
                    rows = await fetch(api.host, "SELECT run_id FROM runs WHERE client_id = :c AND principal->>'subject_id' = :s",
                                       c=api.kernel.host.settings.client_id, s=SUBJECT_PREFIX + "aabbccddeeff")
                    if rows:
                        async with api.host.engine.begin() as connection:
                            await connection.execute(text("UPDATE runs SET status = 'waiting_approval' WHERE run_id = :r"),
                                                     {"r": rows[0]["run_id"]})
                        return
                    await asyncio.sleep(0.02)
            import asyncio
            parker = asyncio.create_task(park_it())
            reply = await api.client.post("/v1/chat/completions", headers=asserted("aabbccddeeff"),
                                          json={"model": "m", "messages": [{"role": "user", "content": "refund my order"}]})
            await parker
            run = await api.client.get(f"/api/runs/{reply.json()['x_agentogami']['run_id']}", headers=asserted("aabbccddeeff"))
            return reply, run

    reply, run = on_the_host(root, waiting())
    body = reply.json()
    assert reply.status_code == 200 and body["choices"][0]["message"]["content"] == WAITING_TEXT
    assert body["x_agentogami"]["status"] == "waiting_approval" and body["choices"][0]["finish_reason"] == "stop"
    assert run.json()["status"] == "waiting_approval" and run.json()["output"] == WAITING_TEXT
