"""Tenancy sweep (05.73 review, replacing the retired test_t_tenancy_1_workspace_routes_hide_cross_tenant_ids).

Every route under /api/workspaces/{id}/... is enumerated from the app's own router, so a route added later is covered without
touching this file. Each is called with a principal that does not own the workspace and with an id that does not exist, and the
two answers must be the same bytes: a foreign workspace is indistinguishable from an absent one.
"""
import asyncio
import re
from pathlib import Path

import pytest
from starlette.routing import Route
from test_api import ALICE, BOB, CAROL, api_client, api_db, on_the_host, serving
from wiring_harness import settings_for

from fastapi.routing import iter_route_contexts
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


_WORKSPACE_ROUTE = re.compile(r"^/api/workspaces/\{(?P<param>\w+)\}(?P<rest>/.*)?$")
_UNKNOWN = "ws_aaaaaaaaaaaa"


def workspace_routes(app):
    """(method, path template, id parameter) of every route under /api/workspaces/{id}, one per method."""
    found = []
    for route in iter_route_contexts(app.routes):
        match = _WORKSPACE_ROUTE.match(getattr(route, "path", ""))
        if match is None or not isinstance(route.original_route, Route):
            continue
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            found.append((method, route.path, match["param"]))
    return sorted(set(found))


_SESSION_ROUTE = re.compile(r"^/api/sessions/\{session_id\}(/.*)?$")


def session_routes(app):
    found = set()
    for route in iter_route_contexts(app.routes):
        if _SESSION_ROUTE.match(getattr(route, "path", "")) and isinstance(route.original_route, Route):
            found |= {(method, route.path, "session_id") for method in route.methods - {"HEAD", "OPTIONS"}}
    return sorted(found)


def fill(path, param, workspace_id):
    """The path with the workspace id and every other parameter given a value its pattern accepts."""
    values = {param: workspace_id}

    def other(match):
        name = match["name"].split(":")[0]
        if name in values:
            return values[name]
        if "version" in name or name in {"n", "to", "from_v", "to_v"}:
            return "1"
        if "diff" in name:
            return "v1-v2"
        return "x1"

    return re.sub(r"\{(?P<name>[^}]+)\}", other, path)


_RUN_BODY = {"input": "hello", "request_key": "sweep-key-1"}


def body_for(method, path):
    """A body each route's own validation accepts, so the ownership check, not request validation, is what answers."""
    if method not in {"POST", "PUT", "PATCH"}:
        return {}
    return {"json": _RUN_BODY if path.endswith("/runs") else {}}


async def call(client, method, path, headers):
    try:
        response = await asyncio.wait_for(client.request(method, path, headers=headers, **body_for(method, path)), timeout=20)
    except asyncio.TimeoutError:
        return "STREAMED", b""
    return response.status_code, response.content


async def sweep(client, app, workspace_id, foreign_principals):
    """Every (route, foreign principal) whose answer for the real-but-foreign workspace differs from the answer for an unknown id,
    or is not a 404 at all."""
    problems, calls = [], 0
    targets = [(m, p, param, [(param, "")]) for m, p, param in workspace_routes(app)]
    targets += [(m, p, param, [(param, "agent:"), (param, "brain:")]) for m, p, param in session_routes(app)]
    for method, path, param, prefixes in targets:
        for _, prefix in prefixes:
            real = fill(path, param, prefix + workspace_id)
            absent = fill(path, param, prefix + _UNKNOWN)
            for name, who in foreign_principals.items():
                foreign, unknown = await call(client, method, real, who), await call(client, method, absent, who)
                calls += 1
                if foreign != unknown or unknown[0] != 404:
                    problems.append(f"{name} {method} {path} [{prefix or 'workspace'}]: foreign {foreign[0]} vs unknown {unknown[0]}")
    return problems, calls


@pytest.mark.postgres
def test_every_workspace_route_answers_a_foreign_principal_exactly_as_an_unknown_id(api_db, tmp_path: Path) -> None:
    """The retired test_t_tenancy_1 swept about 22 hand-listed routes. Ownership is now one dependency, which nothing made a route
    take; this sweeps whatever the app serves: /api/workspaces/{id}/..., and the session routes that name a workspace through the
    `agent:` and `brain:` session ids (runs and attachments). Same status and same bytes, and the answer is 404."""
    root = api_client(tmp_path)

    async def scenario() -> None:
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            workspace_id = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            owner = await api.client.get(f"/api/workspaces/{workspace_id}/status", headers=ALICE)
            assert owner.status_code == 200, "the workspace must exist for its owner, or the sweep proves nothing"
            app = create_app(api.kernel, await authenticator_for(api.kernel))
            routes = workspace_routes(app)
            # The enumeration must not shrink silently: these families are served and swept.
            paths = {path for _, path, _ in routes} | {path for _, path, _ in session_routes(app)}
            for expected in ("/api/workspaces/{ws_id}/status", "/api/workspaces/{ws_id}/export", "/api/workspaces/{ws_id}/vault",
                             "/api/workspaces/{ws_id}/files/{path:path}", "/api/workspaces/{workspace_id}/agent/runs",
                             "/api/workspaces/{ws_id}/spec/rollback", "/api/sessions/{session_id}/runs",
                             # 05.58: the Studio's conversation routes (list, one, import) are swept like every other
                             "/api/workspaces/{workspace_id}/conversations", "/api/workspaces/{workspace_id}/conversations/{source}/{session_id}",
                             "/api/workspaces/{workspace_id}/conversations/{source}/{session_id}/import",
                             "/api/sessions/{session_id}/attachments"):
                assert expected in paths, expected
            assert len(routes) >= 40
            problems, calls = await sweep(api.client, app, workspace_id, {"other tenant": CAROL, "same tenant other user": BOB})
            assert calls >= 100
            assert problems == []

    on_the_host(root, scenario())
