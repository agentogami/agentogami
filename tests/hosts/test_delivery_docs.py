"""T05.53c: the OpenAPI docs switch and the schema of the delivery surface (work item 05.53; hosts/delivery.py).

- `test_openapi_docs_and_sdk_generated` (T05.53c; the SDK half is in `test_delivery_sdk.py`): the docs are off until the
  client's delivery file switches them on; once on, the schema holds every route of `DELIVERED_ROUTES` and none of
  the studio, admin or operator routes, and each delivered route is a real route of the host (a rename cannot drop one
  silently); the docs page loads no third-party script.
- `test_delivery_surfaces_exist_only_when_the_file_says`: no delivery file, none of the surfaces (the host is what it was).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from delivery_harness import delivery_client, serving_delivery
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from wiring_harness import settings_for

from fastapi.routing import iter_route_contexts
from agentogami.hosts.delivery_schema import DELIVERED_ROUTES, OPERATIONS, delivery_openapi
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres


@postgres
def test_openapi_docs_and_sdk_generated(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root) as api:
            return {
                "schema": await api.client.get("/api/openapi.json"),
                "page": await api.client.get("/api/docs"),
                "script": await api.client.get("/api/docs.js"),
                "routes": {(method, route.path) for route in iter_route_contexts(api.app.routes) for method in (getattr(route, "methods", None) or ())},
            }

    seen = on_the_host(root, scenario())
    assert seen["schema"].status_code == 200
    schema = seen["schema"].json()
    assert schema["openapi"].startswith("3.") and schema["info"]["title"] == "assist-minimal API"
    schema_routes = {(method.upper(), path) for path, item in schema["paths"].items() for method in item}
    assert schema_routes == set(DELIVERED_ROUTES), (set(DELIVERED_ROUTES) ^ schema_routes)
    assert set(DELIVERED_ROUTES) <= seen["routes"], "a delivered route is not a route of the host"
    assert not [path for path in schema["paths"] if path.startswith(("/api/workspaces", "/api/admin", "/api/policy", "/api/credentials"))]
    assert schema["components"]["securitySchemes"]["bearer"]["scheme"] == "bearer"
    assert schema["paths"]["/api/healthz"]["get"]["security"] == []
    assert schema["paths"]["/widget/v1/session"]["post"]["security"] == []
    assert schema["paths"]["/v1/chat/completions"]["post"]["security"] == [{"bearer": []}]
    assert schema["security"] == [{"bearer": []}]
    # Every operation is named, has an answer, and each body a handler reads is in the schema (read from the route).
    operations = {item["operationId"]: (path, method) for path, methods in schema["paths"].items()
                  for method, item in methods.items()}
    assert len(operations) == len(DELIVERED_ROUTES) and all(name[0].islower() for name in operations)
    with_body = {name for name, (path, method) in operations.items() if "requestBody" in schema["paths"][path][method]}
    assert with_body == {"startRun", "continueRunFresh", "decideApproval", "createChatCompletion",
                         "createWidgetSession", "sendWidgetMessage", "sendFeedback", "sendWidgetFeedback",
                         "leaveWidgetContact", "checkInWidgetAnswer"}   # The hand-off contact and the check-in
    for path, methods in schema["paths"].items():
        for method, item in methods.items():
            assert item["responses"] and all(code.isdigit() for code in item["responses"]), (path, method)
    schemas = schema["components"]["schemas"]
    for needed in ("StartBody", "RunResult", "DecisionBody", "ChatCompletionRequest", "SessionBody", "MessageBody", "Approval", "FeedbackBody"):
        assert needed in schemas, needed
    assert schemas["SessionBody"]["additionalProperties"] is False, "an unknown field is refused, and the schema says so"
    assert "event-stream" in str(schema["paths"]["/api/runs/{run_id}/events"]["get"]["responses"]["200"])
    page = seen["page"]
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert not re.search(r"https?://", page.text + seen["script"].text), "the docs page loads nothing from another site"
    assert seen["script"].status_code == 200 and "openapi.json" in seen["script"].text


@postgres
def test_delivery_surfaces_exist_only_when_the_file_says(api_db: PgSchema, tmp_path: Path) -> None:
    bare = delivery_client(tmp_path / "bare", file=False)
    docs_off = delivery_client(tmp_path / "off", docs=False, openai=False, widget=False)

    async def probe(root: Path, schema) -> dict:
        async with serving_delivery(settings_for(schema, tmp_path, root), root) as api:
            return {path: (await api.client.get(path, headers=ALICE)).status_code
                    for path in ("/api/openapi.json", "/api/docs", "/api/docs.js", "/v1/models", "/widget/v1/config")}

    nothing = on_the_host(bare, probe(bare, api_db))
    assert nothing == {path: 404 for path in nothing}, "no delivery file: none of the surfaces"
    off = on_the_host(docs_off, probe(docs_off, api_db))
    assert off == {path: 404 for path in off}, "a file that switches nothing on serves nothing"


@postgres
def test_a_route_cannot_be_missing_from_the_schema(api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The failure T05.53c names: a delivered route the schema does not list, or lists without a route, is an error."""
    from agentogami.hosts import delivery_schema

    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> list[str]:
        problems: list[str] = []
        async with serving_delivery(settings, root) as api:
            delivery_openapi(api.app, api.kernel)  # the real app and the table agree
            monkeypatch.setattr(delivery_schema, "OPERATIONS", OPERATIONS[:-1])
            monkeypatch.setattr(delivery_schema, "DELIVERED_ROUTES", DELIVERED_ROUTES[:-1])
            try:
                delivery_openapi(api.app, api.kernel)
            except RuntimeError as error:
                problems.append(str(error))
            monkeypatch.undo()

            async def extra() -> dict:
                return {}
            api.app.add_api_route("/v1/embeddings", extra, methods=["POST"])
            try:
                delivery_openapi(api.app, api.kernel)
            except RuntimeError as error:
                problems.append(str(error))
        return problems

    problems = on_the_host(root, scenario())
    assert len(problems) == 2
    assert "unlisted" in problems[0] and "/widget/v1/runs/{run_id}/events" in problems[0]
    assert "POST /v1/embeddings" in problems[1]


@postgres
def test_a_project_named_by_studios_internal_id_shows_no_internal_id(api_db: PgSchema, tmp_path: Path) -> None:
    """M8 (full-stack run, lane B): a project exported before the export named the agent carries Studio's id (`ws_...`) as its
    name, which became the delivered agent's OpenAPI title, `/v1/models` id and chat page title. None shows it: a generic
    title and model id take its place (a name the person gave is shown as it is: assist-minimal, in the test above)."""
    from wiring_harness import edit_yaml
    root = delivery_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(name="ws_0123456789ab"))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root) as api:
            return {"schema": await api.client.get("/api/openapi.json"),
                    "models": await api.client.get("/v1/models", headers=ALICE),
                    "config": await api.client.get("/widget/v1/config")}

    seen = on_the_host(root, scenario())
    assert seen["schema"].json()["info"]["title"] == "Agent API"
    assert seen["models"].json()["data"][0]["id"] == "agent"
    assert seen["config"].json()["title"] == "Assistant"
    assert "ws_0123456789ab" not in seen["schema"].text + seen["models"].text + seen["config"].text


@postgres
def test_the_chat_page_is_never_titled_by_the_exports_project_name(api_db: PgSchema, tmp_path: Path) -> None:
    """The served export of an agent that had no name is named `agent` (its project name), which became the public chat page's
    heading and browser title. The page shows the generic title until the agent has a name."""
    from wiring_harness import edit_yaml
    root = delivery_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(name="agent"))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root) as api:
            return (await api.client.get("/widget/v1/config")).json()

    assert on_the_host(root, scenario())["title"] == "Assistant"
