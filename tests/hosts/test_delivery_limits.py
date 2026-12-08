"""F2: per-address rate limits on the public surfaces (hosts/delivery_limits.py; Hermes ArtifactRateLimiter ported).

- `test_sliding_window_limiter`: the ported limiter's window, its bounded table, IPv6 as a /64.
- `test_client_address_trusts_forwarded_for_only_behind_the_package_proxy`.
- `test_widget_session_and_messages_are_limited_per_address`: 429 with Retry-After, before the token or body is read;
  another address has its own budget only when the proxy is trusted; the window slides.
- `test_openai_completions_are_limited_before_the_key_is_looked_at`: the OpenAI envelope, no run started.
- `test_limits_come_from_the_delivery_file`: defaults, overrides, refusals; the package turns the proxy trust on.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from delivery_harness import SITE, PUBLIC_KEY, delivery_client, serving_delivery, working
from test_api import ALICE, api_db, fetch, no_network, on_the_host  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.client import load_client
from agentogami.hosts.delivery import DeliveryRefused, load_delivery
from agentogami.hosts.delivery_limits import MAX_KEYS, DeliveryLimits, RateLimiter, client_address
from agentogami.testing.census.models import Text
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres


def request(host="10.0.0.1", forwarded=None):
    headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return SimpleNamespace(client=SimpleNamespace(host=host), headers=headers)


def test_sliding_window_limiter() -> None:
    now = [1000.0]
    limiter = RateLimiter(window_seconds=60, max_requests=3, clock=lambda: now[0])
    assert [limiter.allow("a") for _ in range(4)] == [True, True, True, False]
    assert limiter.allow("b"), "another key has its own budget"
    now[0] += 30
    assert not limiter.allow("a") and limiter.retry_after("a") == 31
    now[0] += 31
    assert limiter.allow("a"), "the window slides: the first three hits are out of it"
    assert not limiter.allow("") and not limiter.allow(None)
    limiter.reset("a")
    assert limiter.allow("a")


def test_limiter_table_is_bounded() -> None:
    now = [0.0]
    limiter = RateLimiter(window_seconds=60, max_requests=1, clock=lambda: now[0])
    for index in range(MAX_KEYS):
        assert limiter.allow(f"k{index}")
    assert not limiter.allow("one-more"), "a table full of live keys refuses a new key (memory stays bounded)"
    assert not limiter.allow("k0"), "an existing key is still counted"
    now[0] += 61
    assert limiter.allow("one-more"), "expired keys are pruned"


def test_client_address_trusts_forwarded_for_only_behind_the_package_proxy() -> None:
    spoofed = request(host="172.18.0.5", forwarded="198.51.100.9")
    assert client_address(spoofed, trusted_proxy=False) == "172.18.0.5", "any client can send the header"
    assert client_address(spoofed, trusted_proxy=True) == "198.51.100.9"
    assert client_address(request(host="172.18.0.5", forwarded="1.2.3.4, 198.51.100.9"), trusted_proxy=True) == "198.51.100.9"
    assert client_address(request(host="203.0.113.7"), trusted_proxy=True) == "203.0.113.7"
    assert client_address(request(host="2001:db8:1:2:aaaa::1"), trusted_proxy=False) == \
        client_address(request(host="2001:db8:1:2:bbbb::9"), trusted_proxy=False), "one IPv6 /64 is one machine"
    assert client_address(SimpleNamespace(client=None, headers={}), trusted_proxy=False) == "unknown"
    # N2: an IPv4-mapped peer is that IPv4 address, not one bucket for every mapped peer.
    assert client_address(request(host="::ffff:203.0.113.7"), trusted_proxy=False) == "203.0.113.7"
    assert client_address(request(host="::ffff:203.0.113.8"), trusted_proxy=False) != client_address(request(host="::ffff:203.0.113.7"), trusted_proxy=False)


def limited_client(tmp_path: Path, **limits) -> Path:
    return delivery_client(tmp_path, limits={"window_s": 60, "session": 3, "messages": 2, "completions": 2, **limits})


@postgres
@pytest.mark.parametrize("trusted", [False, True], ids=["untrusted-proxy", "trusted-proxy"])
def test_widget_session_and_messages_are_limited_per_address(api_db: PgSchema, tmp_path: Path, monkeypatch, trusted) -> None:
    if trusted:
        monkeypatch.setenv("AGENTOGAMI_TRUST_PROXY", "1")
    root = limited_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("one"), Text("two"), Text("three")]) as api:
            limiter = api.app.state.delivery_limiter
            now = [5000.0]
            limiter.set_clock(lambda: now[0])
            seen: dict = {}
            origin = {"Origin": SITE}
            body = {"public_key": PUBLIC_KEY}
            first = await api.client.post("/widget/v1/session", json=body, headers={**origin, "X-Forwarded-For": "198.51.100.1"})
            token = {"Authorization": f"Bearer {first.json()['token']}", **origin}
            await api.client.post("/widget/v1/session", json=body, headers={**origin, "X-Forwarded-For": "198.51.100.1"})
            await api.client.post("/widget/v1/session", json=body, headers={**origin, "X-Forwarded-For": "198.51.100.1"})
            seen["fourth"] = await api.client.post("/widget/v1/session", json=body, headers={**origin, "X-Forwarded-For": "198.51.100.1"})
            seen["other_address"] = await api.client.post("/widget/v1/session", json=body, headers={**origin, "X-Forwarded-For": "198.51.100.2"})
            async with working(api.kernel):
                sent = [await api.client.post("/widget/v1/messages", headers={**token, "X-Forwarded-For": "198.51.100.1"},
                                              json={"input": f"hi {n}", "request_key": f"k{n}"}) for n in range(3)]
                seen["messages"] = [r.status_code for r in sent]
                seen["messages_429"] = sent[2]
                # Limited before anything is read: a request with no token and a broken body is 429 too.
                seen["no_token_limited"] = await api.client.post("/widget/v1/messages", content=b"{broken",
                                                                 headers={"X-Forwarded-For": "198.51.100.1"})
                now[0] += 61
                seen["after_window"] = await api.client.post("/widget/v1/messages", headers={**token, "X-Forwarded-For": "198.51.100.1"},
                                                             json={"input": "later", "request_key": "k-later"})
            seen["runs"] = await fetch(api.host, "SELECT run_id FROM runs WHERE client_id = :c", c=api.kernel.host.settings.client_id)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["fourth"].status_code == 429 and int(seen["fourth"].headers["retry-after"]) >= 1
    assert (seen["other_address"].status_code == 201) is trusted, "a forged forwarded address is a fresh budget only behind the proxy"
    assert seen["messages"] == [202, 202, 429]
    assert seen["messages_429"].json() == {"detail": "too many requests"}
    assert seen["no_token_limited"].status_code == 429, "the limit is checked before the token and the body"
    assert seen["after_window"].status_code == 202
    assert len(seen["runs"]) == 3, "only the allowed messages started a run"


@postgres
def test_openai_completions_are_limited_before_the_key_is_looked_at(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(
        tmp_path, widget=False, limits={"window_s": 60, "session": 3, "messages": 2, "completions": 2})
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("a"), Text("b")]) as api:
            async with working(api.kernel):
                chat = {"messages": [{"role": "user", "content": "hi"}]}
                first = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat)
                second = await api.client.post("/v1/chat/completions", headers=ALICE, json={"messages": [{"role": "user", "content": "again"}]})
                third = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat)
                models = await api.client.get("/v1/models", headers=ALICE)
            import time
            api.app.state.delivery_limiter.set_clock(lambda: time.time() + 120)  # a new window
            flood = [await api.client.post("/v1/chat/completions", json=chat) for _ in range(3)]
            return [first, second, third], models, flood, await fetch(api.host, "SELECT run_id FROM runs WHERE client_id = :c",
                                                                      c=api.kernel.host.settings.client_id)

    replies, models, flood, runs = on_the_host(root, scenario())
    assert [r.status_code for r in replies] == [200, 200, 429]
    assert replies[2].json()["error"]["code"] == "rate_limit_exceeded" and int(replies[2].headers["retry-after"]) >= 1
    assert replies[2].json()["error"]["type"] == "rate_limit_error"
    assert models.status_code == 200, "listing the model is not limited"
    assert [r.status_code for r in flood] == [401, 401, 429], "an unauthenticated flood is limited too"
    assert len(runs) == 2


def test_limits_come_from_the_delivery_file(tmp_path: Path) -> None:
    default = load_delivery(load_client(delivery_client(tmp_path / "d", limits={}), "dev"))
    assert default.limits == DeliveryLimits() and (default.limits.session, default.limits.messages,
                                                   default.limits.completions, default.limits.window_s) == (10, 20, 30, 60.0)
    assert default.widget.identity_max_age_s == 900, "a short signed-blob window by default (review F7)"
    custom = load_delivery(load_client(delivery_client(tmp_path / "c", limits={"messages": 5, "window_s": 30}), "dev"))
    assert (custom.limits.messages, custom.limits.session, custom.limits.window_s) == (5, 10, 30.0)
    for name, bad in {"zero": {"session": 0}, "unknown": {"burst": 3}, "window": {"window_s": 0}, "string": {"messages": "many"}}.items():
        with pytest.raises(DeliveryRefused) as refused:
            load_delivery(load_client(delivery_client(tmp_path / name, limits=bad), "dev"))
        assert "limits" in str(refused.value), name
