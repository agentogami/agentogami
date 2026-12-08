"""A live team (internal) agent's team chat, the served agent's side (hosts/delivery.py, hosts/delivery_widget.py).

A team agent's chat page is the public chat page's own channel (`/widget/v1`) in team mode: it serves no anonymous visitor and no
client-signed identity. A session is minted only for a team member the platform names (`X-Agentogami-Member`), beside this agent's
own gateway secret (`X-Agentogami-Gateway`, checked against its sha256); every later call carries both again, and the visitor token
must be that same member's. Attack tests: no secret, a wrong secret, no member, a malformed member, another member's token, a
client-signed identity and an anonymous body are each refused; a customer agent cannot be put in team mode; a team agent without the
gateway digest does not start.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from delivery_harness import PUBLIC_KEY, delivery_client, serving_delivery, widget_block
from test_api import api_db, fetch, no_network, on_the_host  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.client import load_client
from agentogami.hosts.delivery import DeliveryRefused, load_delivery
from agentogami.hosts.delivery_widget import member_subject
from agentogami.testing.census.models import Text
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
PLATFORM = "https://app.example.test"
GATEWAY_SECRET = "gateway-secret-for-this-agent-0123456789abcdef"
DIGEST = hashlib.sha256(GATEWAY_SECRET.encode()).hexdigest()
ALI = member_subject("c1", "t1", "ali")
BITA = member_subject("c1", "t1", "bita")


def team_widget(**more):
    return widget_block(**{"team": True, "allowed_origins": [PLATFORM], "identity_secret": None,
                           "scopes": ["text.read", "knowledge.read", "tools.execute"], **more})


def team_client(tmp_path: Path, **more) -> Path:
    return delivery_client(tmp_path, widget=team_widget(**more), audience="internal", channels=("authenticated_api",))


def platform(member: str | None = ALI, secret: str | None = GATEWAY_SECRET, token: str | None = None) -> dict[str, str]:
    headers = {"Origin": PLATFORM}
    if secret is not None:
        headers["X-Agentogami-Gateway"] = secret
    if member is not None:
        headers["X-Agentogami-Member"] = member
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def test_member_subject_is_stable_opaque_and_per_person() -> None:
    assert ALI == member_subject("c1", "t1", "ali") and ALI != BITA
    assert ALI != member_subject("c1", "t2", "ali"), "another account's person is another member"
    assert ALI.startswith("team.") and "ali" not in ALI and len(ALI) == len("team.") + 24


def test_team_mode_is_for_an_internal_agent_only(tmp_path: Path) -> None:
    """stays: a customer agent cannot be put in team mode, an internal agent without team mode still takes no widget, and a
    team chat takes no client-signed identity (there is no client server to sign one) and only a team member's scopes."""
    customer = delivery_client(tmp_path / "customer", widget=team_widget())
    with pytest.raises(DeliveryRefused) as refused:
        load_delivery(load_client(customer, "dev"))
    assert "team chat is for an internal agent" in str(refused.value)

    plain = delivery_client(tmp_path / "plain", audience="internal", channels=("authenticated_api",))
    with pytest.raises(DeliveryRefused):
        load_delivery(load_client(plain, "dev"))

    signed = delivery_client(tmp_path / "signed", widget=team_widget(identity_secret={"secret": "widget/identity"}),
                             audience="internal", channels=("authenticated_api",))
    with pytest.raises(DeliveryRefused):
        load_delivery(load_client(signed, "dev"))

    operator = delivery_client(tmp_path / "operator", widget=team_widget(scopes=["credentials.write"]),
                               audience="internal", channels=("authenticated_api",))
    with pytest.raises(DeliveryRefused):
        load_delivery(load_client(operator, "dev"))

    loaded = load_delivery(load_client(team_client(tmp_path / "team"), "dev"))
    assert loaded.widget is not None and loaded.widget.team is True


@postgres
def test_a_team_agent_without_the_gateway_digest_does_not_start(api_db: PgSchema, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENTOGAMI_DEVELOPER_GATEWAY_SHA256", raising=False)
    root = team_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> None:
        with pytest.raises(DeliveryRefused) as refused:
            async with serving_delivery(settings, root):
                pass
        assert "gateway" in str(refused.value)

    on_the_host(root, scenario())


@postgres
def test_team_chat_serves_only_the_member_the_platform_names(api_db: PgSchema, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENTOGAMI_DEVELOPER_GATEWAY_SHA256", DIGEST)
    root = team_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("hello team")]) as api:
            seen: dict = {}
            post = lambda path, headers, body: api.client.post(path, headers=headers, json=body)   # noqa: E731
            anonymous = {"public_key": PUBLIC_KEY}
            seen["no_secret"] = await post("/widget/v1/session", platform(secret=None), anonymous)
            seen["wrong_secret"] = await post("/widget/v1/session", platform(secret="not-" + GATEWAY_SECRET), anonymous)
            seen["no_member"] = await post("/widget/v1/session", platform(member=None), anonymous)
            seen["bad_member"] = await post("/widget/v1/session", platform(member="ali"), anonymous)
            seen["signed"] = await post("/widget/v1/session", platform(),
                                        {"public_key": PUBLIC_KEY, "user_id": "42", "ts": 1, "hmac": "a" * 64})
            ali = await post("/widget/v1/session", platform(), anonymous)
            seen["ali"] = ali
            token = ali.json()["token"]
            body = {"input": "hi team", "request_key": "k-1"}
            seen["as_bita"] = await post("/widget/v1/messages", platform(member=BITA, token=token), body)
            seen["token_only"] = await post("/widget/v1/messages", platform(member=None, secret=None, token=token), body)
            seen["sent"] = await post("/widget/v1/messages", platform(token=token), body)
            # the team chat's secret opens no developer key on a team agent: the API still takes the staff token only
            seen["as_key"] = await api.client.get("/v1/models", headers={"X-Agentogami-Gateway": GATEWAY_SECRET,
                                                                         "X-Agentogami-Key": "0123456789ab"})
            seen["runs"] = await fetch(api.host, "SELECT principal->>'subject_id' AS subject_id FROM runs WHERE client_id = :c",
                                       c=api.kernel.host.settings.client_id)
            seen["origins"] = await fetch(api.host, "SELECT payload->>'origin' AS origin FROM outbox_events "
                                          "WHERE type = 'run.admitted' AND client_id = :c", c=api.kernel.host.settings.client_id)
            current = await api.kernel.composer._authority.current(api.kernel.host.settings.client_id, "t1", "widget-user:" + ALI)
            seen["staff"] = None if current is None else current.client_staff
            seen["scopes"] = None if current is None else sorted(current.principal.scopes)
            return seen

    seen = on_the_host(root, scenario())
    for refused in ("no_secret", "wrong_secret", "no_member", "bad_member"):
        assert seen[refused].status_code == 401, refused
    assert seen["signed"].status_code == 403, "a team chat takes no client-signed identity"
    assert seen["ali"].status_code == 201 and seen["ali"].json()["identified"] is True
    assert seen["as_bita"].status_code == 401, "a member's token is that member's only"
    assert seen["token_only"].status_code == 401, "a token without the platform's word is refused"
    assert seen["sent"].status_code == 202
    assert seen["as_key"].status_code == 401, "a team agent takes no developer key"
    assert [row["subject_id"] for row in seen["runs"]] == ["widget-user:" + ALI]
    assert {row["origin"] for row in seen["origins"]} == {"unclassified"}
    assert seen["staff"] is False, "a team member on the chat is never client staff: approvals stay the team's in Studio"
    assert seen["scopes"] == ["knowledge.read", "text.read", "tools.execute"]
