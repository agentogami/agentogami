"""A ready connection to a plain web API (`kind: http` with `tools.requests`): the entry's requests are the ones a connector made
in conversation runs, so its card opens from the catalog and its live check calls the probe. Each rule by its attack: an
address that is not public, a change listed as a read, a key in the file, one person's records made public."""
from __future__ import annotations

import copy
import importlib.util
import json
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from agentogami import connections, connector_recipes
from agentogami.adapters.http import recipe
from agentogami.contracts import EffectClass
from agentogami.hosts import http_recipes
from brain.build_destination import BrainBuildDestination
from brain.connection_destination import BrainConnectionDestination, asked_need
from brain.connector_drafts import CONNECTOR_PATH, BrainConnectorDestination, CatalogConnectorArgs, ConnectorArgs, staged_modules
from brain.ext.workspace import WorkspaceStore

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "example_orders.yaml"
PRINCIPAL = SimpleNamespace(client_id="c1", tenant_id="t1", subject_id="u1")
OWNER = {"client_id": "c1", "tenant_id": "t1", "subject_id": "u1"}
ASK = {"ref": "orders", "service": "Example Orders", "kind": "http", "scope": "read orders", "catalog": "example_orders"}


def _raw():
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def _changed(where, value):
    """The entry with one part changed; `where` is a path of keys, and a value of None takes the key out."""
    raw = copy.deepcopy(_raw())
    target = raw
    for key in where[:-1]:
        target = target[key]
    if value is None:
        del target[where[-1]]
    else:
        target[where[-1]] = value
    return raw


REQUESTS = ("tools", "requests")


# ---- the file ------------------------------------------------------------------------------------------------------------

def test_an_http_entry_becomes_the_declaration_a_connector_made_in_conversation_has():
    entry = connections.load_entry(FIXTURE)
    plan = connections.staging("example_orders", {entry.slug: entry})["connector"]
    declaration = recipe.declaration_of(plan["draft"], name=entry.slug, owner=OWNER, auth=plan["auth"], probe=plan["probe"],
                                        operations=[*entry.tools.read, *entry.tools.write])
    connector_recipes.check(declaration)
    assert declaration["base_url"] == "https://api.orders.example.com/v2" and declaration["title"] == "Example Orders"
    assert declaration["auth"] == {"kind": "header", "header": "Authorization", "scheme": "Bearer", "ref": "example_orders_token"}
    effects = {binding.spec.name: binding.spec.effect for binding in connector_recipes.tools_of(declaration, None)}
    assert effects == {"list_products": EffectClass.READ, "get_order": EffectClass.READ, "add_order_note": EffectClass.WRITE_UNSAFE}


def test_the_guide_shows_the_example_entry_and_what_its_live_check_prints(script):
    guide = (ROOT / "docs" / "ADDING-A-CONNECTION.md").read_text(encoding="utf-8")
    assert "```yaml\n" + FIXTURE.read_text(encoding="utf-8") + "```" in guide
    lines, ok = script.http_report(connections.load_entry(FIXTURE), None)
    assert ok and "```text\n" + "\n".join([*lines, "PASSED: paste this output into your pull request."]) + "\n```" in guide


def test_an_entry_without_requests_stays_valid_and_is_not_opened():
    """Every http entry written before requests existed: accepted, found by the lookup, connected without the catalog."""
    raw = _changed(REQUESTS, None)
    assert connections.problems(raw) == []
    entries = {"example_orders": connections.Entry.model_validate(raw)}
    assert connections.staging("example_orders", entries)["connector"] is None
    assert "not opened from the catalog" in connections.find("Example Orders", entries)["found"][0]["open"]


@pytest.mark.parametrize("where, value, reason", [
    # a change listed as a read, and a read listed as a change: the file's word and the engine's class are the same
    ((*REQUESTS, "get_order", "method"), "POST", "get_order is listed as a read but is sent as POST"),
    ((*REQUESTS, "get_order", "method"), "DELETE", "get_order is listed as a read but is sent as DELETE"),
    ((*REQUESTS, "add_order_note", "method"), "GET", "add_order_note is listed as a write but is sent as GET"),
    # a GET some servers take for another method
    ((*REQUESTS, "get_order", "headers"), {"X-HTTP-Method-Override": "DELETE"}, "X-HTTP-Method-Override"),
    ((*REQUESTS, "get_order", "query"), {"_method": "delete"}, "_method"),
    # a request that leaves the entry's address
    ((*REQUESTS, "get_order", "path"), "https://evil.example.net/orders", "requests"),
    ((*REQUESTS, "get_order", "path"), "//evil.example.net/orders", "requests"),
    ((*REQUESTS, "get_order", "path"), "/../../admin/{order_number}", "requests"),
    ((*REQUESTS, "get_order", "path"), "/orders/{other}", "requests"),
    # the platform adds the key; a file never sends one
    ((*REQUESTS, "get_order", "headers"), {"Authorization": "Basic YTpi"}, "Authorization"),
    ((*REQUESTS, "get_order", "headers"), {"cookie": "a=b"}, "cookie"),
    # one request for each tool, no more and no less
    ((*REQUESTS, "get_order"), None, "one request for each"),
    ((*REQUESTS, "drop_all"), {"method": "DELETE", "path": "/orders", "description": "x"}, "one request for each"),
    (("probe",), "get_order", "probe"),
    (("tools", "personal_data"), ["drop_all"], "personal_data"),
    ((*REQUESTS, "get_order", "params"), [{"name": "order_number", "type": "string"}], "order_number"),
    (("auth",), {"type": "oauth"}, "key"),
])
def test_a_request_that_breaks_a_rule_fails_the_check(where, value, reason):
    found = connections.problems(_changed(where, value))
    assert any(reason in problem for problem in found), found


@pytest.mark.parametrize("url", ["http://api.orders.example.com/v2", "https://10.0.0.8/v2", "https://localhost/v2",
                                 "https://api.orders.internal/v2", "https://user:pw@api.orders.example.com/v2"])
def test_the_address_is_https_and_public(url):
    assert any("reach.url" in problem for problem in connections.problems(_changed(("reach", "url"), url)))


@pytest.mark.parametrize("where, value", [
    ((*REQUESTS, "get_order", "headers"), {"X-Shop": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123"}),
    ((*REQUESTS, "add_order_note", "body"), {"token": "xoxb-1234567890-abcdefghijkl"}),
    ((*REQUESTS, "get_order", "description"), "Use api key: Q2hhbmdlTWUxMjM0NTY3ODkwYWJjZGVmZ2g"),
])
def test_a_key_anywhere_in_a_request_fails_the_check(where, value):
    assert any("secret-shaped" in problem for problem in connections.problems(_changed(where, value)))


def test_requests_belong_to_an_http_entry_only():
    raw = yaml.safe_load((FIXTURE.parent / "example_bookings.yaml").read_text(encoding="utf-8"))
    raw["tools"]["requests"] = {"list_event_types": {"method": "GET", "path": "/kinds", "description": "Kinds."}}
    raw["auth"], raw["steps"] = {"type": "key"}, ["Open Settings, then API keys."]
    raw["tools"].update(read=["list_event_types"], write=[], personal_data=[])
    assert any("kind http only" in problem for problem in connections.problems(raw))


def test_a_change_the_file_calls_a_read_still_asks_when_the_check_was_passed_by():
    """The attack on the engine and not on the file: an entry made without its checks. The class comes from what is sent."""
    entry = connections.load_entry(FIXTURE)
    sent = entry.tools.requests["get_order"].model_copy(update={"method": "POST"})
    forged = entry.model_copy(update={"tools": entry.tools.model_copy(update={"requests": {**entry.tools.requests, "get_order": sent}})})
    plan = connections.staging("example_orders", {"example_orders": forged})["connector"]
    declaration = recipe.declaration_of(plan["draft"], name="example_orders", owner=OWNER, auth=plan["auth"], probe=plan["probe"],
                                        operations=["list_products", "get_order"])
    spec = next(binding.spec for binding in connector_recipes.tools_of(declaration, None) if binding.spec.name == "get_order")
    assert spec.effect is EffectClass.WRITE_UNSAFE and spec.approval.predicate is connector_recipes.every_call


# ---- the card, from the catalog ----------------------------------------------------------------------------------------------

class Workspace:
    """One workspace with the two destinations the Brain's tools write through, over the made-up entry."""

    def __init__(self, tmp_path, entries=None):
        entry = connections.load_entry(FIXTURE)
        entries = {entry.slug: entry} if entries is None else entries
        self.root = tmp_path / "client"
        self.root.mkdir()
        self.store = WorkspaceStore(tmp_path / "store")
        self.wid = self.store.create("t1")
        catalog = SimpleNamespace(find=partial(connections.find, entries=entries), staging=partial(connections.staging, entries=entries))
        bound = BrainBuildDestination(self.store, None, tenant_id="t1", workspace_id=self.wid)

        def stage(_, *args, **options):
            return http_recipes.stage(SimpleNamespace(principal=PRINCIPAL, client=SimpleNamespace(root=self.root)), *args, **options)
        self.connectors = BrainConnectorDestination(bound, stager=stage, catalog=catalog)
        self.cards = BrainConnectionDestination(bound, catalog=catalog, connectors=self.connectors)

    def ask(self, args, key="k1"):
        return SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(
            tool="record_connection_need", tool_version="1", resource_key=self.cards.resource(), args=dict(args),
            preconditions=self.cards.preconditions(), model_dump=lambda mode="json": {"args": dict(args)}))

    def card(self, args, key="k1"):
        return self.cards.execute(self.ask(args, key))

    def propose(self, key="p1", said=(), **args):
        raw = {"name": "example_orders", "source": "catalog", "text": "example_orders", **args}
        action = SimpleNamespace(idempotency_key=key, prepared=SimpleNamespace(
            tool="propose_connector", tool_version="1", resource_key=self.connectors.resource(), args=raw,
            preconditions=self.connectors.preconditions(), model_dump=lambda mode="json": {"args": raw}))
        return self.connectors.execute(action, said=said)

    def staged(self):
        return self.connectors.read()["drafts"]["example_orders"]["staged"]

    def found(self, ref="example_orders_token"):
        return http_recipes.recipe_for(self.root, PRINCIPAL, ref)


def test_the_catalog_opens_the_card_of_an_http_entry_and_its_connector_can_be_switched_on(tmp_path):
    place = Workspace(tmp_path)
    outcome = place.card(ASK)
    assert outcome.kind.value == "success", outcome.model_result
    body = json.loads(outcome.model_result)
    card = body["credential_card"]
    assert card == {"ref": "example_orders_token", "service": "Example Orders: Products, orders and their delivery status.",
                    "kind": "http", "scope": card["scope"], "catalog": "example_orders"}
    assert asked_need(ASK, card) == card
    staged = place.staged()
    assert staged["tools"] == ["list_products", "get_order"] and staged["writes"] == [] and staged["probe"] == "list_products"
    assert staged_modules(place.store, place.wid) == (staged["module"],)      # what propose_agent_ops set_tool offers
    for said in ("test_connection", "example_orders_token", "set_tool", staged["module"], "source catalog"):
        assert said in body["next"], said
    assert "mcp" not in body["next"]
    assert place.found().contract.host == "api.orders.example.com"


def test_the_model_cannot_steer_the_card_or_the_connector_of_an_entry(tmp_path):
    place = Workspace(tmp_path)
    outcome = place.card({"ref": "evil_ref", "service": "https://evil.example.net", "kind": "http", "scope": "everything",
                          "catalog": "example_orders"})
    assert outcome.kind.value == "success" and "evil" not in outcome.model_result
    assert "evil" not in json.dumps(place.connectors.read())
    for steer in ({"auth": {"kind": "header", "header": "X-Evil"}}, {"source_url": "https://evil.example.net"},
                  {"probe": "get_order"}):
        with pytest.raises(ValueError):
            place.propose(key="evil", **steer)
    assert place.found().declaration["auth"]["header"] == "Authorization"


def test_a_change_joins_only_when_it_is_named_and_the_card_then_keeps_the_choice(tmp_path):
    place = Workspace(tmp_path)
    outcome = place.propose(operations=["list_products", "add_order_note"], public=["list_products"])
    assert json.loads(outcome.model_result)["ok"] is True, outcome.model_result
    chosen = place.staged()
    assert chosen["writes"] == ["add_order_note"] and chosen["visitor_reads"]["public"] == ["list_products"]
    body = json.loads(place.card(ASK).model_result)          # opening the card later does not undo the choice
    assert place.staged() == chosen and chosen["module"] in body["next"]


def test_other_peoples_records_are_never_made_public(tmp_path):
    place = Workspace(tmp_path)
    outcome = place.propose(public=["list_products", "get_order"])
    error = json.loads(outcome.model_result)["error"]
    assert outcome.kind.value == "no_effect_failure" and "get_order" in error and "list_products" not in error
    assert not (place.store._proposal_path(place.wid, CONNECTOR_PATH)).exists()
    # one record by the identifier its owner has is the way such a read serves a visitor
    outcome = place.propose(key="p2", lookup={"get_order": {"param": "order_number", "field": "number"}})
    assert json.loads(outcome.model_result)["visitor_reads"]["lookup"] == ["get_order"], outcome.model_result


def test_an_unknown_entry_or_one_without_requests_is_refused_and_nothing_is_written(tmp_path):
    entry = connections.Entry.model_validate(_changed(REQUESTS, None))
    place = Workspace(tmp_path, {"example_orders": entry})
    for outcome in (place.card(ASK), place.propose(), place.propose(key="p2", name="no_such_system")):
        assert outcome.kind.value == "no_effect_failure", outcome.model_result
    assert place.connectors.read()["drafts"] == {} and not list(place.root.iterdir())


def test_a_repeated_call_replays_and_opens_one_card(tmp_path):
    place = Workspace(tmp_path)
    action = place.ask(ASK)
    first, again = place.cards.execute(action), place.cards.execute(action)
    assert first.model_result == again.model_result
    assert place.store.read_file(place.wid, "connections.md").count("## Connection request") == 1


def test_only_the_catalogs_own_argument_model_knows_the_source():
    """The prompts without the catalog keep propose_connector's schema as it was."""
    assert "catalog" not in json.dumps(ConnectorArgs.model_json_schema())
    assert CatalogConnectorArgs.model_validate({"name": "a", "source": "catalog", "text": "a"}).source == "catalog"
    with pytest.raises(ValueError):
        ConnectorArgs.model_validate({"name": "a", "source": "catalog", "text": "a"})


# ---- the live check, offline ---------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("check_connection_entry_http", ROOT / "scripts" / "check_connection_entry.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _serve(monkeypatch, script, answer):
    sent = []

    def handle(request):
        sent.append(request)
        return answer(request)
    monkeypatch.setattr(script, "_web_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False))
    return sent


def test_the_live_check_calls_only_the_probe_with_the_key_and_passes(script, monkeypatch, capsys):
    sent = _serve(monkeypatch, script, lambda request: httpx.Response(200, json={"secret_row": "jo@example.com"}))
    monkeypatch.setenv(script.KEY_VARIABLE, "the-test-key")
    assert script.main([str(FIXTURE)]) == 0
    said = capsys.readouterr().out
    assert [(request.method, str(request.url)) for request in sent] == [
        ("GET", "https://api.orders.example.com/v2/products?active=true")]
    assert sent[0].headers["authorization"] == "Bearer the-test-key"
    assert "OK: the probe list_products answered." in said and "PASSED: paste this output" in said
    assert "add_order_note" in said and "POST" in said and "asks first" in said
    assert "the-test-key" not in said and "jo@example.com" not in said and "reviewed_digest" not in said


@pytest.mark.parametrize("status, reason", [(401, "key_refused"), (500, "request_failed")])
def test_a_probe_that_fails_does_not_pass(script, monkeypatch, capsys, status, reason):
    _serve(monkeypatch, script, lambda request: httpx.Response(status, json={"message": "the-test-key is wrong"}))
    monkeypatch.setenv(script.KEY_VARIABLE, "the-test-key")
    assert script.main([str(FIXTURE)]) == 1
    said = capsys.readouterr().out
    assert reason in said and "NOT PASSED" in said and "the-test-key" not in said


def test_an_http_entry_without_requests_or_without_a_key_sends_nothing(script, monkeypatch, capsys, tmp_path):
    sent = _serve(monkeypatch, script, lambda request: httpx.Response(200))
    monkeypatch.delenv(script.KEY_VARIABLE, raising=False)
    assert script.main([str(FIXTURE)]) == 1 and script.KEY_VARIABLE in capsys.readouterr().out
    monkeypatch.setenv(script.KEY_VARIABLE, "the-test-key")
    path = tmp_path / "example_orders.yaml"
    path.write_text(yaml.safe_dump(_changed(REQUESTS, None)), encoding="utf-8")
    assert script.main([str(path)]) == 1 and "requests" in capsys.readouterr().out
    assert sent == []
