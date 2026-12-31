"""A POST that only reads (agentogami/graphql_reads.py, `connector_recipes.is_read`): the platform takes a request for a read only when
its own fixed GraphQL text proves it. By its attacks: each text that is not one plain query is a write, which asks first, or is refused
when the file or the module is read; and no argument, header or address part ever changes what the text says."""
from __future__ import annotations

import ast
import asyncio
import copy
import json
from collections import Counter
from pathlib import Path

import httpx
import pytest
import yaml
from test_http_entries import OWNER, Workspace, script  # noqa: F401 - `script` is a fixture

from agentogami import connections, connector_recipes, graphql_reads
from agentogami.adapters.http import recipe
from agentogami.contracts import EffectClass, OutcomeKind, Secret

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "example_graph.yaml"
REQUESTS = ("tools", "requests")
READ = "query Orders($query: String!, $first: Int!) { orders(first: $first, query: $query) { nodes { name status } } }"

# A text that parses but is not a plain query: it goes out only after somebody's yes
WRITES = {
    "a mutation named like a query": "mutation query($query: String) { orders(query: $query) { id } }",
    "a mutation named like its read": "mutation Orders { orders { id } }",
    "whitespace and commas before the keyword": "\n\n , ,\n   mutation,\n Orders { orders { id } }",
    "an alias that hides a mutation's name": "query { mutation: ordersDelete { id } }",
    "a field called like a change": "query { shop { subscription } }",
    "a query called mutation": "query mutation { shop { name } }",
    "a change in a fragment on the root of changes": "query Orders { ...Drop } fragment Drop on Mutation { ordersDelete { id } }",
    "the same written inline": "query Orders { ... on Mutation { ordersDelete { id } } }",
    "a directive on the query": "query Orders @run(as: MUTATION) { shop { name } }",
    "a directive on a field": "query Orders { shop { name @include(if: true) } }",
    "a directive on a fragment": "query Orders { shop { ...Name } } fragment Name on Shop @live { name }",
    "a directive on a variable": "query Orders($a: Int @live) { shop { name } }",
}
# A text the platform never sends: the file or the module that holds it is refused
REFUSED = {
    "two operations": "query Orders { shop { name } } mutation Drop { ordersDelete { id } }",
    "two queries": "query A { shop { name } } query B { shop { id } }",
    "a comment before the keyword": "# only reads\nquery Orders { shop { name } }",
    "a comment that hides a change by its line end": "query Orders { shop { name } } # \rmutation Drop { ordersDelete { id } }",
    "a byte order mark": "\ufeffquery Orders { shop { name } }",
    "a line separator": "query Orders { shop { name } }\u2028mutation Drop { a }",
    "a subscription": "subscription Orders { shop { name } }",
    "a definition of a type": "query Orders { shop { name } } type Shop { name: String }",
    "only a fragment": "fragment Name on Shop { name }",
    "a batch": '[{"query": "{ shop { name } }"}]',
    "not GraphQL": "drop table orders",
    "the id of a persisted query": "ecf4edb46db40b5132295c0291d62fb65d6759a9eedfa4d5d612dd5ec54a6b38",
    "an unfinished text": "query Orders { shop { name }",
    "nothing": "  ",
    "too deep": "{a" * 1900,
    "too long": "{ " + "a " * 2000 + "}",
}


def _raw():
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def _entry():
    return connections.load_entry(FIXTURE)


def _changed(name="find_orders", **fields):
    """The entry with fields of one request changed; None takes the field out."""
    raw = copy.deepcopy(_raw())
    request = raw["tools"]["requests"][name]
    for key, value in fields.items():
        request.pop(key, None) if value is None else request.update({key: value})
    return raw


def _declaration(entry=None, **kwargs):
    entry = entry or _entry()
    plan = connections.connector(entry)
    return recipe.declaration_of(plan["draft"], name=entry.slug, owner=OWNER, auth=plan["auth"], probe=plan["probe"],
                                 operations=[*entry.tools.read, *entry.tools.write], **kwargs)


def _with(text, variables=None):
    """The declaration as a module would hold it, with another text in find_orders: the engine's own check, whatever a file said."""
    declaration = copy.deepcopy(_declaration())
    tool = next(tool for tool in declaration["tools"] if tool["name"] == "find_orders")
    tool["graphql"], tool["params"] = text, []
    tool.pop("variables")
    if variables:
        tool["variables"] = variables
    return declaration


def _call(declaration, name, args, answer=None, *, probe=False, **kwargs):
    sent = []

    def answered(request):
        sent.append(request)
        return httpx.Response(200, json=answer if answer is not None else {"data": {"shop": {"name": "Blue Lamp"}}})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answered), trust_env=False) as client:
            async def secret(ref):
                return Secret("value-of-" + ref.secret)
            found = recipe.decode(declaration)
            if probe:
                return await recipe.probe(found, client=client, secret=secret, env="prod")
            return await recipe.call(found, name, args, client=client, secret=secret, env="prod", **kwargs)
    return asyncio.run(exercise()), sent


# ---- what is a read --------------------------------------------------------------------------------------------------------

def test_a_proven_query_is_a_read_and_a_mutation_at_the_same_address_asks_first():
    declaration = _declaration()
    connector_recipes.check(declaration)
    specs = {binding.spec.name: binding.spec for binding in connector_recipes.tools_of(declaration, None)}
    assert {name: spec.effect for name, spec in specs.items()} == {
        "get_shop": EffectClass.READ, "find_orders": EffectClass.READ, "tag_order": EffectClass.WRITE_UNSAFE}
    assert specs["tag_order"].approval.predicate is connector_recipes.every_call
    said = {binding.spec.name: binding.fn.__doc__ for binding in connector_recipes.tools_of(declaration, None)}
    assert "Reads Example Graph (POST /graphql.json)" in said["find_orders"]
    assert "Changes data in Example Graph (POST /graphql.json)" in said["tag_order"]
    # a module is read back to the same declaration, so the proof is made again wherever it runs
    module, source = recipe.module_name(declaration), recipe.source_of(declaration)
    assert recipe.read_declaration(module, source) == declaration


@pytest.mark.parametrize("text", [READ, "{ shop { name } }", "query { shop { ...Name } } fragment Name on Shop { name }",
                                  'query { orders(query: "mutation { drop }") { id } }', "query($a: Int = 5) { shop { name } }"])
def test_one_query_with_its_fragments_is_a_read(text):
    assert graphql_reads.only_reads(text) and connector_recipes.is_read({"method": "POST", "graphql": text})


@pytest.mark.parametrize("text", WRITES.values(), ids=WRITES.keys())
def test_a_text_that_is_no_plain_query_asks_first(text):
    assert not graphql_reads.only_reads(text)
    spec = next(item.spec for item in connector_recipes.tools_of(_with(text), None) if item.spec.name == "find_orders")
    assert spec.effect is EffectClass.WRITE_UNSAFE and spec.approval.predicate is connector_recipes.every_call
    # and a file that calls it a read does not ship
    found = connections.problems(_changed(graphql=text, variables=None, params=None))
    assert any("find_orders is listed as a read but is sent as POST" in problem for problem in found), found


@pytest.mark.parametrize("text", REFUSED.values(), ids=REFUSED.keys())
def test_a_text_the_platform_cannot_vouch_for_is_refused_when_it_is_read(text, tmp_path, caplog):
    assert not graphql_reads.only_reads(text)
    declaration = _with(text)
    with pytest.raises(ValueError):
        connector_recipes.check(declaration)
    with pytest.raises(recipe.RecipeRefused):
        recipe.decode(declaration)
    raw = _changed(graphql=text, variables=None, params=None)
    assert connections.problems(raw)
    # the refusal is recorded, and the entry is not offered
    (tmp_path / "example_graph.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert connections.catalog(tmp_path) == {} and "example_graph.yaml left out" in caplog.text


@pytest.mark.parametrize("text", [None, 5, ["{ shop { name } }"], {"query": "{ shop { name } }"}, b"{ shop { name } }"])
def test_a_text_that_is_no_text_proves_nothing(text):
    assert not connector_recipes.is_read({"method": "POST", "graphql": text})
    with pytest.raises(ValueError):
        connector_recipes.check(_with(text))


@pytest.mark.parametrize("body", [{"query": "{ shop { name } }"},
                                  {"extensions": {"persistedQuery": {"version": 1, "sha256Hash": "ecf4edb4"}}}], ids=["a query", "a persisted query"])
def test_a_post_whose_body_looks_like_a_query_stays_a_write(body):
    """The proof is made from `graphql` alone: a free body may hold anything a parameter or an API makes of it, and an id says nothing."""
    assert not connector_recipes.is_read({"method": "POST", "path": "/graphql.json", "body": body})
    found = connections.problems(_changed(graphql=None, variables=None, params=None, body=body))
    assert any("find_orders is listed as a read but is sent as POST" in problem for problem in found), found


# ---- nothing beside the text says what runs ----------------------------------------------------------------------------------

@pytest.mark.parametrize("fields", [
    {"body": {"extensions": {"persistedQuery": {"version": 1, "sha256Hash": "ecf4edb4"}}}}, {"query": {"documentId": "ecf4edb4"}},  # a saved text
    {"body": {"query": "mutation { drop }"}}, {"body": {"operationName": "Drop"}}, {"body": [{"query": "{ a }"}]},   # a second body, a batch
    {"method": "GET"}, {"method": "PUT"},
    {"query": {"query": "mutation { drop }"}}, {"query": {"operationName": "{text}"}},          # a server may take it from the address
    {"path": "/{text}/graphql.json"},
    {"headers": {"Content-Type": "application/graphql"}}, {"headers": {"X-HTTP-Method-Override": "DELETE"}}, {"headers": {"X-Run": "{text}"}},
    {"variables": {"query": "{text}", "first": 5, "operationName": "Drop"}},                     # not a variable of the text
    {"variables": {"query": "{other}", "first": 5}}, {"variables": {"first": 5}},
    {"variables": {"query": "{text}", "first": 5}, "params": [{"name": "text", "type": "string"}]},
    {"graphql": None},
], ids=str)
def test_a_graphql_request_holds_its_text_and_its_variables_and_nothing_else(fields):
    assert connections.problems(_changed(**fields))
    declaration = copy.deepcopy(_declaration())
    tool = next(tool for tool in declaration["tools"] if tool["name"] == "find_orders")
    for key, value in fields.items():
        value = [{"required": False, **param} for param in value] if key == "params" else value
        tool.pop(key) if value is None else tool.update({key: value})
    with pytest.raises(ValueError):
        connector_recipes.check(declaration)


@pytest.mark.parametrize("change", [{"headers": {"content-type": "application/graphql"}}, {"headers": {"X-Method-Override": "PUT"}},
                                    {"auth": {"kind": "query", "parameter": "query", "ref": "example_graph_key"}}], ids=str)
def test_the_connector_around_it_says_nothing_either(change):
    with pytest.raises(ValueError, match="GraphQL"):
        connector_recipes.check({**_declaration(), **change})


@pytest.mark.parametrize("value", ["mutation { ordersDelete { id } }", '" }) { id } } mutation Drop { a } #', "{text}", "$query", "\u2028}"])
def test_an_argument_that_carries_query_text_stays_a_value(value):
    outcome, (request,) = _call(_declaration(), "find_orders", {"text": value})
    assert outcome.kind is OutcomeKind.SUCCESS
    assert json.loads(request.content) == {"query": _raw()["tools"]["requests"]["find_orders"]["graphql"],
                                           "variables": {"query": value, "first": 5}}
    assert request.method == "POST" and request.headers["content-type"] == "application/json" and not request.url.query


def test_a_field_with_a_parameters_name_is_not_filled_in():
    raw = _changed(graphql="query($q: String) { shop(q: $q) {name} }", variables={"q": "{name}"},
                   params=[{"name": "name", "type": "string"}])
    assert connections.problems(raw) == []
    _, (request,) = _call(_declaration(connections.Entry.model_validate(raw)), "find_orders", {"name": "Blue"})
    assert json.loads(request.content) == {"query": "query($q: String) { shop(q: $q) {name} }", "variables": {"q": "Blue"}}
    _, (request,) = _call(_declaration(connections.Entry.model_validate(raw)), "find_orders", {})
    assert json.loads(request.content)["variables"] == {}


# ---- the call ------------------------------------------------------------------------------------------------------------------

def test_the_key_test_sends_the_probes_text():
    said, (request,) = _call(_declaration(), None, None, probe=True)
    assert said == {"ok": True, "error": None} and "query Shop" in json.loads(request.content)["query"]
    # a GraphQL API answers 200 also when it refuses
    said, _ = _call(_declaration(), None, None, {"errors": [{"message": "ACCESS_DENIED"}]}, probe=True)
    assert said == {"ok": False, "error": "request_failed"}


@pytest.mark.parametrize("name, answer, kind", [
    ("find_orders", {"errors": [{"message": "Throttled"}]}, OutcomeKind.NO_EFFECT_FAILURE),
    ("find_orders", {"data": None, "errors": [{"message": "Throttled"}]}, OutcomeKind.NO_EFFECT_FAILURE),
    ("find_orders", {"data": {"orders": None}, "errors": [{"message": "Access denied for orders"}]}, OutcomeKind.NO_EFFECT_FAILURE),
    ("find_orders", {"data": {"orders": {"nodes": []}, "shop": None}, "errors": [{"message": "Access denied"}]}, OutcomeKind.SUCCESS),
    ("find_orders", {"data": {"orders": {"nodes": []}}}, OutcomeKind.SUCCESS),
    # nothing ran without `data`; a change that began and gave nothing may have happened
    ("tag_order", {"errors": [{"message": "Throttled"}]}, OutcomeKind.NO_EFFECT_FAILURE),
    ("tag_order", {"data": {"tagsAdd": None}, "errors": [{"message": "Internal error"}]}, OutcomeKind.UNCERTAIN),
    ("tag_order", {"data": {"tagsAdd": {"userErrors": []}}}, OutcomeKind.SUCCESS),
], ids=str)
def test_an_error_with_status_200_is_not_an_answer(name, answer, kind):
    args = {"text": "1001"} if name == "find_orders" else {"order_id": "7", "tag": "gift"}
    outcome, sent = _call(_declaration(), name, args, answer)
    assert outcome.kind is kind and len(sent) == 1, outcome
    if kind is OutcomeKind.NO_EFFECT_FAILURE:
        assert outcome.model_result["error"] == "api_error" and answer["errors"][0]["message"] in outcome.model_result["message"]
    if kind is OutcomeKind.SUCCESS:
        assert ("left out a part" in str(outcome.model_result.get("message"))) is ("errors" in answer)


def test_a_read_that_keeps_some_fields_does_not_repeat_the_apis_words():
    declaration = _declaration(keep={"find_orders": ["data.orders.nodes.name"]})
    outcome, _ = _call(declaration, "find_orders", {"text": "x"}, {"errors": [{"message": "no order of ann@example.com"}]})
    assert "ann@example.com" not in json.dumps(outcome.model_result["message"]) and "with an error" in outcome.model_result["message"]
    outcome, _ = _call(declaration, "find_orders", {"text": "x"}, {"data": {"orders": {"nodes": [{"name": "#1", "email": "ann@example.com"}]}}})
    assert outcome.model_result["body"] == {"data": {"orders": {"nodes": [{"name": "#1"}]}}}


def test_a_lookup_by_one_identifier_sends_it_as_a_variable_and_the_visitors_own_id_is_not_shown():
    declaration = _declaration(lookup={"find_orders": {"param": "text", "field": "data.orders.nodes.name"}})
    assert connector_recipes.visitor_reads(declaration)["lookup"] == ["find_orders"]
    with pytest.raises(recipe.RecipeRefused, match="changes data"):
        _declaration(lookup={"tag_order": {"param": "tag", "field": "data.tagsAdd"}})
    bound = copy.deepcopy(_declaration())
    next(tool for tool in bound["tools"] if tool["name"] == "find_orders")["visitor"] = "text"
    outcome, (request,) = _call(bound, "find_orders", {"text": "visitor-77"})
    assert json.loads(request.content)["variables"]["query"] == "visitor-77"
    assert "visitor-77" not in json.dumps(outcome.model_result) and outcome.model_result["request"]["body"]["variables"]["first"] == 5


def test_a_self_tests_change_goes_to_the_stand_in_by_its_text():
    found, effects = recipe.decode(_declaration()), []

    async def exercise(name, args):
        async with httpx.AsyncClient(transport=recipe.fake_transport(found, effects=effects), trust_env=False) as client:
            async def secret(ref):
                return Secret("x")
            return await recipe.call(found, name, args, client=client, secret=secret, env="prod")
    assert asyncio.run(exercise("tag_order", {"order_id": "7", "tag": "gift"})).model_result["body"]["operation"] == "tag_order"
    assert asyncio.run(exercise("find_orders", {"text": "x"})).model_result["status"] == 404      # the stand-in holds no data to read
    assert [name for name, *_ in effects] == ["tag_order"] and effects[0][3]["variables"] == {"id": "7", "tags": ["gift"]}


def test_a_connector_without_a_graphql_text_keeps_its_hash():
    """The new fields are absent when unused, so a delivered connector's module is still read under its own name. The hash is the one this
    entry had before they existed."""
    entry = connections.load_entry(FIXTURE.parent / "example_orders.yaml")
    declaration = _declaration(entry)
    assert not any({"graphql", "variables"} & set(tool) for tool in declaration["tools"])
    assert connector_recipes.version(declaration) == "0e4df29552f1e081d07ec502c86a855a14d2c7076189dfa20a3cb09a69672bf3"


def test_the_card_opens_from_the_catalog_with_the_reads(tmp_path):
    place = Workspace(tmp_path, {"example_graph": _entry()})
    made = json.loads(place.card({"ref": "graph", "service": "Example Graph", "kind": "http", "scope": "read orders",
                                  "catalog": "example_graph"}).model_result)
    assert made["credential_card"]["ref"] == "example_graph_token"
    (module,) = {path.name for path in place.root.rglob("agentogami_conn_*")}
    held = recipe.read_declaration(module, next(place.root.rglob(module + "/__init__.py")).read_text(encoding="utf-8"))
    assert [tool["name"] for tool in held["tools"]] == ["get_shop", "find_orders"]


def test_the_guide_shows_the_example_request():
    text = FIXTURE.read_text(encoding="utf-8")
    request = text[text.index("    find_orders:\n"):text.index("    tag_order:\n")]
    assert "```yaml\n" + request + "```" in (ROOT / "docs" / "ADDING-A-CONNECTION.md").read_text(encoding="utf-8")


# ---- one place decides -----------------------------------------------------------------------------------------------------------

# How often a function compares a method by itself, for another reason than "does this tool only read"
OTHER_REASONS = {
    "agentogami/connector_recipes.py:is_read": 2,             # the one place
    "agentogami/connector_recipes.py:_graphql": 1,            # a GraphQL text goes by POST
    "agentogami/connector_recipes.py:_tool": 1,               # the methods a connector sends at all
    "agentogami/adapters/http/recipe.py:_tool_of": 1,         # the same, for a draft
    "agentogami/adapters/renderer.py:_render": 1,             # a page's own requests to the renderer
    "agentogami/hosts/agent_gateway.py:mcp_calls": 1,         # the method of an MCP message
    "agentogami/hosts/mcp_oauth.py:_form": 1,                 # how a sign-in client says who it is
}


def _judges(source: str, *, entries: bool = False) -> Counter:
    """How often each function of `source` compares a tool's `method` by itself; with `entries` also a ready connection's request's."""
    found: Counter = Counter()

    def named(node):
        if isinstance(node, ast.Subscript):
            return isinstance(node.slice, ast.Constant) and node.slice.value == "method" and getattr(node.value, "id", None) != "scope"
        if isinstance(node, ast.Call):
            return (isinstance(node.func, ast.Attribute) and node.func.attr == "get" and bool(node.args)
                    and isinstance(node.args[0], ast.Constant) and node.args[0].value == "method"
                    and getattr(node.func.value, "id", None) != "scope")
        return entries and isinstance(node, ast.Attribute) and node.attr == "method"

    def walk(node, where):
        for child in ast.iter_child_nodes(node):
            inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else where
            if isinstance(child, ast.Compare) and any(named(part) for side in (child.left, *child.comparators) for part in ast.walk(side)):
                found[inside] += 1
            walk(child, inside)
    walk(ast.parse(source), "<module>")
    return found


def test_only_is_read_decides_whether_a_tool_reads():
    """A new place that compares the method would take a proven GraphQL read for a write, or a change for a read. Ask `is_read`; only a
    comparison that is about something else goes in OTHER_REASONS, with its reason."""
    assert _judges("def f(tool):\n    return [t for t in tool if t['method'] != 'GET']") == {"f": 1}
    assert _judges("def f(tool):\n    return tool.get('method') in WRITES") == {"f": 1}
    assert _judges("def f(request):\n    return request.method == 'GET'", entries=True) == {"f": 1}
    assert _judges("def f(tool, scope):\n    return is_read(tool) or scope['method'] == 'GET'") == {}
    found = {}
    for folder in ("agentogami", "clients/brain/src", "scripts"):
        for path in (ROOT / folder).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            entries = path.name == "connections.py" or "agentogami.connections" in source or "import connections" in source
            found.update({f"{path.relative_to(ROOT)}:{name}": count for name, count in _judges(source, entries=entries).items()})
    assert found == OTHER_REASONS
