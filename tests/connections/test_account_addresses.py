"""A ready connection whose accounts each have a host of their own (`https://{shop}.vendor.example`, `reach.asks`) and whose key is a
client ID and a client secret exchanged for a short-lived token. By their attacks: a value that would lead the request or the
secret to another host, a blank anywhere but in the vendor's own host, a token header the file or the model could steer."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest
import yaml
from test_http_entries import OWNER, PRINCIPAL, Workspace, _serve, script  # noqa: F401 - `script` is a fixture

from agentogami import connections, connector_recipes
from agentogami.adapters.http import recipe
from agentogami.contracts import Secret
from agentogami.hosts import http_recipes

FIXTURE = Path(__file__).resolve().parent / "example_shops.yaml"
ASK = {"ref": "shop", "service": "Example Shops", "kind": "http", "scope": "read orders", "catalog": "example_shops"}
ID, SECRET = "example_shops_client_id", "example_shops_client_secret"
NOT_ONE_LABEL = ["evil.example.net/", "a.b", "blue-lamp.shops.example.com", "x#", "x?", "x@evil", "x/", "x:8443", "..", "", " blue",
                 "blue ", "Blue", "-blue", "blue-", "blué", "{shop}", "a" * 64, "blue%2eevil", "blue\\evil", "blue\n"]


def _raw():
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def _changed(where, value):
    raw = copy.deepcopy(_raw())
    target = raw
    for key in where[:-1]:
        target = target[key]
    if value is None:
        del target[where[-1]]
    else:
        target[where[-1]] = value
    return raw


def _entries():
    entry = connections.load_entry(FIXTURE)
    return {entry.slug: entry}


def _place(tmp_path):
    return Workspace(tmp_path, _entries())


def _declaration(address="blue-lamp"):
    plan = connections.staging("example_shops", _entries(), address=address)["connector"]
    return recipe.declaration_of(plan["draft"], name="example_shops", owner=OWNER, auth=plan["auth"], probe=plan["probe"])


# ---- the file ------------------------------------------------------------------------------------------------------------

def test_the_persons_part_is_filled_in_the_address_and_in_the_token_address_and_the_rest_is_the_files():
    declaration = _declaration()
    connector_recipes.check(declaration)
    assert declaration["base_url"] == "https://blue-lamp.shops.example.com/api/2026-10"
    assert declaration["auth"] == {"kind": "oauth2_client_credentials", "token_url": "https://blue-lamp.shops.example.com/oauth/token",
                                   "client_id": ID, "client_secret": SECRET, "scope": None, "header": "X-Shop-Access-Token"}
    # both values are bound to the vendor's own host, so neither is ever sent anywhere else
    assert connector_recipes.destinations_of(declaration) == dict.fromkeys((ID, SECRET), "https://blue-lamp.shops.example.com:443")


@pytest.mark.parametrize("value", NOT_ONE_LABEL)
def test_a_value_that_is_more_than_one_part_of_a_host_is_refused(value):
    with pytest.raises(ValueError, match="takes only the part in place of {shop}"):
        connections.staging("example_shops", _entries(), address=value)


@pytest.mark.parametrize("url", [
    "https://{shop}/api", "https://{shop}.com/api", "https://{shop}.example/api",            # nothing of the vendor is left, or too little
    "https://api-{shop}.shops.example.com/api", "https://{shop}x.shops.example.com/api",     # not the whole label
    "https://api.{shop}.example.com/api", "https://shops.example.com/{shop}/api",            # not the first label of the host
    "https://{shop}@shops.example.com/api", "https://shops.example.com:{shop}/api",
    "https://{shop}.{shop}.example.com/api", "https://{shop}.shops.example.com/{shop}", "https://{shop}.shops.example.com/{",
    "https://{Shop}.shops.example.com/api", "http://{shop}.shops.example.com/api"])
def test_the_blank_stands_only_in_front_of_the_vendors_own_host(url):
    for where in (("reach", "url"), ("auth", "token_url")):
        assert connections.problems(_changed(where, url)), (where, url)


@pytest.mark.parametrize("where, value, reason", [
    (("reach", "asks"), None, "give both or neither"),
    (("reach", "url"), "https://api.shops.example.com/v1", "give both or neither"),
    (("auth", "token_url"), "https://{store}.shops.example.com/oauth/token", "another {name}"),
    (("auth", "token_url"), None, "token address"),
    (("auth", "token_url"), "https://10.0.0.8/oauth/token", "auth.token_url"),
    (("auth", "token_url"), "https://login.example.com/token?next=x", "auth.token_url has a query"),
    (("auth", "token_header"), "Cookie", "cookie"),
    (("auth", "header"), "X-Key", "auth.header is for a key only"),
    (("steps",), [], "steps"),
    (("tools", "requests", "get_shop", "headers"), {"x-shop-access-token": "mine"}, "the platform adds the person's key"),
])
def test_an_entry_that_breaks_a_rule_fails_the_check(where, value, reason):
    found = connections.problems(_changed(where, value))
    assert any(reason in problem for problem in found), found


def test_the_other_kinds_take_neither_a_blank_nor_a_token_address():
    raw = yaml.safe_load((FIXTURE.parent / "example_bookings.yaml").read_text(encoding="utf-8"))
    raw["reach"] = {"url": "https://{shop}.bookings.example.com/mcp", "asks": "The first part."}
    assert any("kind http only" in problem for problem in connections.problems(raw))
    raw = yaml.safe_load((FIXTURE.parent / "example_orders.yaml").read_text(encoding="utf-8"))
    raw["auth"] = {"type": "key", "token_url": "https://login.example.com/token"}
    assert any("client_credentials only" in problem for problem in connections.problems(raw))
    with pytest.raises(ValueError, match="one fixed address"):
        connections.filled(connections.load_entry(FIXTURE.parent / "example_orders.yaml"), "blue-lamp")


def test_the_scopes_an_entry_names_are_asked_for_at_the_token_address():
    entry = connections.Entry.model_validate({**_raw(), "scopes": {"read": ["orders.read", "shop.read"]}})
    assert connections.connector(connections.filled(entry, "blue-lamp"))["auth"]["scope"] == "orders.read shop.read"


# ---- the call ------------------------------------------------------------------------------------------------------------

def test_the_two_values_become_one_token_in_the_header_the_api_reads(tmp_path):
    sent = []

    def answer(request):
        sent.append(request)
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "short-lived", "scope": "read", "expires_in": 86399})
        return httpx.Response(200, json={"name": "Blue Lamp"})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer), trust_env=False) as client:
            async def secret(ref):
                return Secret("value-of-" + ref.secret)
            return await recipe.probe(recipe.decode(_declaration()), client=client, secret=secret, env="prod")
    import asyncio
    assert asyncio.run(exercise()) == {"ok": True, "error": None}
    token, call = sent
    assert {request.url.host for request in sent} == {"blue-lamp.shops.example.com"} and token.method == "POST"
    assert dict(parse_qsl(token.content.decode())) == {
        "grant_type": "client_credentials", "client_id": "value-of-" + ID, "client_secret": "value-of-" + SECRET}
    assert call.headers["x-shop-access-token"] == "short-lived" and "authorization" not in call.headers


# ---- the cards, from the catalog -----------------------------------------------------------------------------------------------

def test_the_lookup_says_what_to_ask_and_a_card_without_the_answer_writes_nothing(tmp_path):
    item = connections.find("web shop", _entries())["found"][0]
    asks = _raw()["reach"]["asks"]
    assert item["open"] == f"record_connection_need with catalog example_shops and address; ask the client first: {asks}"
    assert "client ID" in item["sign_in"] and "client secret" in item["sign_in"]
    place = _place(tmp_path)
    for args in (ASK, {**ASK, "address": "blue-lamp.shops.example.com"}, {**ASK, "address": "evil.example.net/x"}):
        outcome = place.card(args)
        assert outcome.kind.value == "no_effect_failure", outcome.model_result
    assert asks in json.loads(place.card(ASK).model_result)["error"]
    assert place.connectors.read()["drafts"] == {} and not list(place.root.iterdir())


def test_each_value_has_its_own_card_and_both_are_of_one_connector(tmp_path):
    place = _place(tmp_path)
    first = json.loads(place.card({**ASK, "address": "blue-lamp"}).model_result)
    assert first["credential_card"]["ref"] == ID
    assert first["credential_card"]["service"] == "Example Shops, client ID: Products and orders of one shop."
    assert SECRET in first["next"] and "open the other the same way" in first["next"]
    # the second card needs no address again: the connector already has it
    second = json.loads(place.card({**ASK, "ref": SECRET}, key="k2").model_result)
    assert second["credential_card"]["ref"] == SECRET and "client secret" in second["credential_card"]["service"]
    module = place.connectors.read()["drafts"]["example_shops"]["staged"]["module"]
    assert module in first["next"] and module in second["next"]
    for ref in (ID, SECRET):
        assert http_recipes.recipe_for(place.root, PRINCIPAL, ref).contract.host == "blue-lamp.shops.example.com"
        assert http_recipes.card_destination(place.root, PRINCIPAL, ref) == {"origin": "https://blue-lamp.shops.example.com:443"}


def test_choosing_other_tools_keeps_the_address_and_another_address_is_another_connector(tmp_path):
    place = _place(tmp_path)
    refused = json.loads(place.propose(name="example_shops", operations=["get_shop", "tag_order"]).model_result)
    assert not refused["ok"] and "record_connection_need" in refused["error"]        # no card yet, so no address to use
    place.card({**ASK, "address": "blue-lamp"})
    chosen = json.loads(place.propose(key="p2", name="example_shops", operations=["get_shop", "tag_order"]).model_result)
    assert chosen["ok"] and chosen["base_url"] == "https://blue-lamp.shops.example.com/api/2026-10", chosen
    held = place.connectors.read()["drafts"]["example_shops"]["staged"]
    place.card({**ASK, "ref": SECRET, "address": "blue-lamp"}, key="k2")
    assert place.connectors.read()["drafts"]["example_shops"]["staged"] == held      # the same address keeps the choice
    place.card({**ASK, "address": "red-lamp"}, key="k3")
    assert place.connectors.read()["drafts"]["example_shops"]["spec"]["base_url"] == "https://red-lamp.shops.example.com/api/2026-10"


def test_a_file_in_the_workspace_cannot_make_another_host_the_held_address():
    entry = _entries()["example_shops"]
    assert connections.address_of(entry, "https://blue-lamp.shops.example.com/api/2026-10") == "blue-lamp"
    for url in ("https://evil.example.net/api/2026-10", "https://evil.example.net/#.shops.example.com/api/2026-10",
                "https://a.b.shops.example.com/api/2026-10", "https://.shops.example.com/api/2026-10", None, 5):
        assert connections.address_of(entry, url) is None


# ---- the live check, offline ---------------------------------------------------------------------------------------------------

def test_the_live_check_takes_the_address_and_the_two_values_and_prints_neither(script, monkeypatch, capsys):  # noqa: F811
    sent = _serve(monkeypatch, script, lambda request: httpx.Response(
        200, json={"access_token": "short-lived", "expires_in": 86399} if request.url.path == "/oauth/token" else {"name": "x"}))
    for variable in script.VALUE_VARIABLES.values():
        monkeypatch.delenv(variable, raising=False)
    assert script.main([str(FIXTURE)]) == 1 and "--address" in capsys.readouterr().out
    assert script.main([str(FIXTURE), "--address", "blue-lamp"]) == 1 and "CONNECTION_CLIENT_SECRET" in capsys.readouterr().out
    monkeypatch.setenv("CONNECTION_CLIENT_ID", "the-id")
    monkeypatch.setenv("CONNECTION_CLIENT_SECRET", "the-secret")
    assert script.main([str(FIXTURE), "--address", "evil.example.net/"]) == 1
    assert sent == []
    capsys.readouterr()
    assert script.main([str(FIXTURE), "--address", "blue-lamp"]) == 0
    said = capsys.readouterr().out
    assert dict(parse_qsl(sent[0].content.decode()))["client_id"] == "the-id"
    assert dict(parse_qsl(sent[0].content.decode()))["client_secret"] == "the-secret"
    assert "PASSED" in said and not any(value in said for value in ("the-id", "the-secret", "short-lived"))
