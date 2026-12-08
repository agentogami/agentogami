"""Product read routers belong to the shipped authenticated ASGI app (05.10)."""

import re
from pathlib import Path

import httpx
import pytest
import test_api
from test_api import ALICE, BOB, OPS, api_client, api_db, no_network, on_the_host, serving, token_values, variable_for
from wiring_harness import edit_yaml, settings_for

from fastapi.routing import iter_route_contexts
from agentogami.contracts import SecretRef

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


ROOT_DIR = Path(__file__).resolve().parents[2]


@pytest.mark.postgres
def test_t0510_shipped_host_registers_product_read_routers_once_with_real_auth(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("t")
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            app = create_app(api.kernel, await authenticator_for(api.kernel))
            expected = {
                "/api/admin/inbox": 1,
                "/api/admin/tenants": 1,
                "/api/workspaces/{ws_id}/telemetry": 1,
            }
            registered = {
                path: sum(getattr(route, "path", None) == path and "GET" in route.methods
                          for route in iter_route_contexts(app.routes))
                for path in expected
            }
            assert registered == expected, "shipped create_app must attach each product read route exactly once"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test",
            ) as client:
                created = await client.post("/api/workspaces", json={}, headers=ALICE)
                assert created.status_code == 201, created.text
                wid = created.json()["workspace_id"]
                telemetry = f"/api/workspaces/{wid}/telemetry"
                for path in ("/api/admin/inbox", "/api/admin/tenants", telemetry):
                    refused = await client.get(path)
                    assert refused.status_code == 401, refused.text
                for path in ("/api/admin/inbox", "/api/admin/tenants"):
                    assert (await client.get(path, headers=ALICE)).status_code == 404
                    allowed = await client.get(path, headers=OPS)
                    assert allowed.status_code == 200, allowed.text
                allowed = await client.get(telemetry, headers=ALICE)
                assert allowed.status_code == 200, allowed.text
                assert allowed.json()["workspace_id"] == wid
                assert (await client.get(telemetry, headers=BOB)).status_code == 404

    on_the_host(root, scenario())


# --- T05.10: every product route Studio calls is served by the one host ---------------------------------------------

UI_SRC = ROOT_DIR / "ui" / "src"
_TEMPLATE = re.compile(r"`((?:/(?:api|v1)/|\$\{\w+\()[^`\n]*)`")  # a template literal that is a path or starts with a helper
_QUOTED = re.compile(r"['\"](/(?:api|v1)/[^'\"\n]*|/api/workspaces)['\"]")
_HOLE = re.compile(r"\$\{[^}]*\}")
_HELPER = re.compile(r"^\$\{(\w+)\([^}]*\)\}")


def ui_api_paths(directory: Path = UI_SRC) -> dict[str, set[str]]:
    """Every `/api` or `/v1` path the UI source names, each `${...}` hole as `{p}`, the query dropped.

    A path built from a local helper (`${path(workspaceId)}/files`, `${base(id)}/starters`) is expanded with the
    helper's own template, so the suffix routes are checked whole; a helper's own template is a path only when the
    helper is also called bare. generated.ts holds types only, never a call."""
    found: dict[str, set[str]] = {}
    for source in sorted(directory.rglob("*.ts*")):
        if source.name in {"generated.ts"}:
            continue
        # The appliance owner's console (Docker feature steps 3 to 8) is another host's page: it calls the routes the
        # delivered container serves (`/api/owner/...`), which the platform host does not mount and must not. That
        # host's own tests check them (tests/hosts/test_console.py, test_owner_access.py, test_model_portal.py).
        if "console" in source.relative_to(directory).parts:
            continue
        text = source.read_text(encoding="utf-8")
        names = {m.group(1) for m in re.finditer(r"\$\{(\w+)\(", text)}
        # a helper's own template, unless every use of the helper adds a suffix (then it names no route itself)
        helpers = {}
        for name in names:
            body = re.search(rf"(?:const|function)\s+{name}\b[^`]*?`(/api/[^`]*)`", text)
            if body is not None:
                helpers[name] = body.group(1)
        literals = [m for m in _TEMPLATE.findall(text)] + _QUOTED.findall(text)
        for literal in literals:
            helper = _HELPER.match(literal)
            if helper is not None:
                if helper.group(1) not in helpers:
                    continue
                literal = helpers[helper.group(1)] + literal[helper.end():]
            path = _HOLE.sub("{p}", literal)
            # a hole that holds its own template literal (`${a ? `?q=${b}` : ''}`) is cut short by the literal regex:
            # what is left of it is a query suffix, not part of the path
            path = path.split("${")[0].split("?")[0].rstrip("/")
            # a template that opens with a hole no helper expands (a phrase built by `${say(`key.${id}`)}: ...`,
            # hostPhrases.ts) is text, not a route: nothing of it is left once the hole is cut
            if not path.startswith("/"):
                continue
            # a comment naming a family of routes (`/api/feedback/*`) is not a call, and a hole glued to a word
            # (`designer${path}`) is a suffix this scan cannot know: DYNAMIC_SUFFIXES names those routes
            if "*" in path or re.search(r"[^/]\{p\}$", path):
                continue
            found.setdefault(path, set()).add(source.name)
        for name, body in helpers.items():
            bare = len(re.findall(rf"(?<![\w$]){name}\(", text)) - len(re.findall(rf"\$\{{{name}\(", text)) \
                - len(re.findall(rf"function\s+{name}\(", text))
            if bare <= 0:
                found.get(_HOLE.sub("{p}", body), set()).discard(source.name)
                if not found.get(_HOLE.sub("{p}", body)):
                    found.pop(_HOLE.sub("{p}", body), None)
    return found


DYNAMIC_SUFFIXES = ("/review/approval", "/review/risk", "/deliver")  # designerFlowClient.ts: act(kind, path, ...)


def unserved_ui_paths(paths, routes) -> list[str]:
    """The UI paths no route of `routes` (a Starlette/FastAPI route list) can serve, whatever the method."""
    patterns = []
    for route in routes:
        template = getattr(route, "path", None)
        if isinstance(template, str):
            patterns.append(re.compile("^" + re.sub(r"\{[^}:]+:path\}", ".+", re.sub(r"\{[^}:]+\}", "[^/]+", template)) + "$"))
    return sorted(path for path in paths if not any(pattern.match(path.replace("{p}", "x")) for pattern in patterns))


# The routes mounted ONLY when the deploy file has `identity.google`. Studio calls them when `/api/auth/session` says
# `google: true`, so the one host is checked in that configuration; with Google off they must not be served (the session
# route, which Studio asks first, is served in both).
GOOGLE_ONLY_ROUTES = ("/api/auth/google/start", "/api/auth/google/callback", "/api/auth/logout")
ALWAYS_SERVED_AUTH_ROUTES = ("/api/auth/session",)


def google_on(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The example client's deploy file with `identity.google` (one invited person) and the secrets it names."""
    section = {"client_id": {"secret": "google_client_id"}, "client_secret": {"secret": "google_client_secret"},
               "public_origin": "https://app.example.test",
               "allow": [{"email": "rita@example.com", "account": "t1", "user": "rita", "scopes": ["text.read"]}]}
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["identity"].update(google=section))
    values = {**token_values(), variable_for(SecretRef(secret="google_client_id")): "registration-test.apps.googleusercontent.com",
              variable_for(SecretRef(secret="google_client_secret")): "GOCSPX-registration-test-secret-01"}
    monkeypatch.setattr(test_api, "token_values", lambda: values)


def served_paths(app) -> set[str]:
    return {route.path for route in iter_route_contexts(app.routes) if isinstance(getattr(route, "path", None), str)}


@pytest.mark.postgres
def test_the_google_routes_are_served_only_when_google_is_on_and_the_session_route_always(api_db, tmp_path_factory, monkeypatch):
    off_path, on_path = tmp_path_factory.mktemp("off"), tmp_path_factory.mktemp("on")
    off_root, on_root = api_client(off_path), api_client(on_path)
    google_on(on_root, monkeypatch)

    async def paths_of(root: Path, tmp: Path) -> set[str]:
        async with serving(settings_for(api_db, tmp, root), root) as api:
            return served_paths(create_app(api.kernel, await authenticator_for(api.kernel)))

    off = on_the_host(off_root, paths_of(off_root, off_path))
    on = on_the_host(on_root, paths_of(on_root, on_path))
    assert set(ALWAYS_SERVED_AUTH_ROUTES) <= off and set(ALWAYS_SERVED_AUTH_ROUTES) <= on
    assert set(GOOGLE_ONLY_ROUTES) <= on, "Studio's Google routes are served when identity.google is configured"
    assert not set(GOOGLE_ONLY_ROUTES) & off, "and are not served without it"


@pytest.mark.postgres
def test_every_product_route_served_by_the_one_host(api_db, tmp_path_factory, monkeypatch):
    """T05.10: the paths Studio's API modules call are all routes of the built kernel host, and none is a `/v1` path. The host
    is served with `identity.google` configured: Studio calls the Google routes only where the host has them, so
    that is the configuration in which every route it can call must be served; `GOOGLE_ONLY_ROUTES` is checked both ways above."""
    tmp_path = tmp_path_factory.mktemp("t")
    root = api_client(tmp_path)
    google_on(root, monkeypatch)
    # The copy routes mount only with the operator's switch on (unset or not `1` leaves them unmounted, the 404 of any other
    # absent route, and `tests/hosts/test_agent_copy_scan.py` holds that). Studio calls them only where the switch is on, so
    # the inventory of every route a host can serve is checked with it on.
    monkeypatch.setenv("AGENTOGAMI_AGENT_COPY", "1")
    paths = ui_api_paths()
    for suffix in DYNAMIC_SUFFIXES:  # `${base(id)}${path}` in designerFlowClient.act: the literals are passed in
        paths.setdefault("/api/workspaces/{p}/designer" + suffix, set()).add("designerFlowClient.ts")
    assert len(paths) > 40, sorted(paths)  # the inventory reads the whole UI API surface, not a stray few
    assert not [path for path in paths if path.startswith("/v1")], "Studio calls a retired /v1 route"

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            # The knowledge routes mount only for a spec that selected knowledge (serve passes the ingestion
            # service then); this root spec has none, and the inventory is of every route a host can serve, so a
            # stand-in service mounts them. Nothing here calls it.
            # The Brain skills routes (SK-A3, `/api/admin/brain-skills*`) mount only on the brain host, which carries its
            # `LoadedBrainSkills`; mark the kernel as `open_kernel` does there (as `test_admin_brain_skills.as_brain`) before the app.
            from agentogami.hosts.brain_skill_roots import LoadedBrainSkills
            object.__setattr__(api.kernel, "_brain_skills", LoadedBrainSkills(spec=api.kernel.spec))
            app = create_app(api.kernel, await authenticator_for(api.kernel), knowledge=object())
            unserved = unserved_ui_paths(paths, iter_route_contexts(app.routes))
            # The team chat's door mounts only where mount_gateway mounts (a server that serves agents with the developer
            # platform's settings), which this root host is not; Studio's team chat client (`teamChatClient.ts`) builds the widget
            # client's calls on its base. Its paths are checked against the team chat router itself: each is a prefix of a route.
            from agentogami.hosts.agent_gateway import team_chat_router
            team = sorted(re.sub(r"\{[^}]+\}", "{p}", route.path) for route in team_chat_router(object(), object()).routes)
            team_paths = [path for path in unserved if "/team-chat" in path]
            for path in team_paths:
                base = re.sub(r"<[^>]+>", "{p}", path).removesuffix("/...")
                assert any(route.startswith(base) for route in team), f"{path} is not a team chat route: {team}"
            unserved = [path for path in unserved if path not in team_paths]
            # The team invite routes mount only with `AGENTOGAMI_TEAM_INVITES=1` and a registry with a team (api.py), which
            # this root host is not; Studio's Settings › Team and the Join banner call them. Each is checked against the team router.
            from agentogami.hosts.team_routes import team_router
            invites = {re.sub(r"\{[^}]+\}", "{p}", route.path) for route in team_router(object(), object(), object(), object()).routes}
            invite_paths = [path for path in unserved if re.sub(r"<[^>]+>", "{p}", path) in invites]
            assert invite_paths, "Studio calls no team invite route: the check below would hide nothing"
            unserved = [path for path in unserved if path not in invite_paths]
            assert unserved == [], "\n".join(unserved)

    on_the_host(root, scenario())


def test_t0510_the_inventory_leaves_out_only_the_appliance_consoles_own_client(tmp_path):
    """The one exclusion is a folder, not a path rule: a Studio file that calls the same route is still named, and the
    console's own client is left out wherever it sits in that folder."""
    (tmp_path / "console").mkdir()
    (tmp_path / "console" / "api.ts").write_text("a('/api/owner/console/backups');\n", encoding="utf-8")
    (tmp_path / "studio.ts").write_text("a('/api/owner/console/backups');\n", encoding="utf-8")
    assert ui_api_paths(tmp_path) == {"/api/owner/console/backups": {"studio.ts"}}


def test_t0510_route_inventory_names_a_path_no_route_serves(tmp_path):
    """The check is not vacuous: a retired `/v1` call, or a route typo, is named."""
    from fastapi import FastAPI

    served = FastAPI()
    served.add_api_route("/api/workspaces/{ws_id}/files/{path:path}", lambda: None)
    served.add_api_route("/api/runs/{run_id}", lambda: None)
    (tmp_path / "client.ts").write_text(
        "const base = (id: string) => `/api/workspaces/${encodeURIComponent(id)}`;\n"
        "a(`${base(ws)}/files/x/y`); a(`/api/runs/${id}?after=1`);\n"
        "a(`/v1/workspaces/${ws}/confirmations`); a('/api/workspace/typo');\n", encoding="utf-8")
    paths = ui_api_paths(tmp_path)
    assert unserved_ui_paths(paths, served.routes) == ["/api/workspace/typo", "/v1/workspaces/{p}/confirmations"]


def test_t0510_route_inventory_skips_what_is_not_a_call(tmp_path):
    """A comment naming `/api/x/*`, a query built by a nested template, and a suffix glued to a word are not paths."""
    (tmp_path / "client.ts").write_text(
        "// the staff side: `/api/feedback/*` exists on every host\n"
        "const q = (w?: string) => a(`/api/feedback/settings${w ? `?workspace_id=${w}` : ''}`);\n"
        "const base = (id: string) => `/api/workspaces/${id}/designer`;\n"
        "b(`${base(ws)}${path}`);\n", encoding="utf-8")
    # a phrase template that opens with a call that is not a path helper (hostPhrases.ts) names no route either
    (tmp_path / "phrases.ts").write_text(
        "const line = (tile: string, text: string) => `${say(`blueprint.tile.${tile}`)}: ${hostPhrase(text, say)}`;\n",
        encoding="utf-8")
    assert ui_api_paths(tmp_path) == {"/api/feedback/settings": {"client.ts"}}
