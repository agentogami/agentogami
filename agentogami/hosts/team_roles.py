"""What a builder and a member may reach: the routes of the app, by role (team builders; deny by default).

A **builder** (`hosts/identity_registry.py`) signs in with their own Google session and acts as the account: they hold the owner's
principal. So the owner's principal cannot tell an owner's request from a builder's; the session's role can, and it is read with the
principal from one snapshot (`_Allowed.role`). `Authenticator.authenticate` refuses a builder's request on every route that is not in
`BUILDER_ROUTES` (or opted in by a host plugin, `allow_builders`): 403 `{"code": "owner_only"}`. Routes added later, and every route
of a host plugin that does not opt in, are owner-only for builders until someone lists them here: forgetting a route makes it
safe, never open.

A **member** reaches only `MEMBER_ROUTES` (the routes that pass `api.bearer(..., team=True)`); every other route answers them 403
`{"code": "member"}`.

Every route of the app is in exactly one of three sets, and `tests/hosts/test_team_builder_gate.py` walks every route of
`create_app` and fails for a route in none (and for a builder route that is refused, or an owner-only route that is not):
- `BUILDER_ROUTES`: building and running the account's agents with the owner: workspaces, the brain's conversations, tests,
  knowledge, connections and the vault, approvals, webhooks, going live (a public link included), reading the providers and setting
  an agent's model, reading usage. Some of these check more themselves.
- `OWNER_ONLY_ROUTES`: what only the owner does (people, the team's invitations, removals and role changes, deleting a workspace, copies and offers, export and the download that runs
  an agent elsewhere, developer keys, the account's model provider keys and defaults), the admin area (the deployment's operator),
  and the machine routes that take a token, the platform's gateway or the appliance owner and never a builder.
- `NO_SESSION_ROUTES`: routes that never read a Studio session (sign-in, health, public pages and the doors outside callers use,
  each with its own proof). Listed so the sweep can tell a new route from a known one.

The `(method, route template)` of a request is the template FastAPI matched (`route_of`): the same text `iter_route_contexts`
gives, so the sweep and the gate read one thing. A request whose template cannot be read is refused to a builder.
"""
from __future__ import annotations

from typing import Any

__all__ = ["BILLING_BUILDER_ROUTES", "BUILDER_ROUTES", "MEMBER_ROUTES", "NO_SESSION_ROUTES", "OWNER_ONLY_ROUTES", "allow_builders", "builder_may",
           "route_of"]

_W = "/api/workspaces/{ws_id}"
_WI = "/api/workspaces/{workspace_id}"
_TEAM_CHAT = _W + "/team-chat/widget/v1"

# The routes a member reaches (`api.bearer(..., team=True)`): the team view, leaving, the team's agents, and the team chat.
MEMBER_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/account/team"), ("POST", "/api/account/team/leave"), ("GET", "/api/team/agents"),
    ("GET", _TEAM_CHAT + "/config"), ("POST", _TEAM_CHAT + "/{call}"), ("GET", _TEAM_CHAT + "/runs/{run_id}"),
    ("GET", _TEAM_CHAT + "/runs/{run_id}/events"), ("POST", _TEAM_CHAT + "/runs/{run_id}/{call}"),
    # A team member's document for the live agent's chat, and its deletion with the conversation (hosts/widget_uploads.py)
    ("POST", _TEAM_CHAT + "/conversations/{conversation_id}/files"), ("DELETE", _TEAM_CHAT + "/conversations/{conversation_id}/files"),
})

BUILDER_ROUTES: frozenset[tuple[str, str]] = frozenset({
    *MEMBER_ROUTES,
    # The team: a builder reads it and leaves (MEMBER_ROUTES); inviting, removing and changing a role are the owner's (below). An
    # invitation of one's own (the handler refuses a person who is already in a team)
    ("GET", "/api/account/invitations"), ("POST", "/api/account/invitations/{account_ref}/join"),
    # Runs, approvals, unknown writes, tasks
    ("POST", "/api/sessions/{session_id}/runs"), ("POST", "/api/sessions/{session_id}/attachments"), ("GET", "/api/attachments/limits"),
    ("GET", "/api/runs/{run_id}"), ("GET", "/api/runs/{run_id}/events"), ("POST", "/api/runs/{run_id}/cancel"),
    ("POST", "/api/runs/{run_id}/resume"), ("POST", "/api/runs/{run_id}/continue-fresh"), ("GET", "/api/runs/{run_id}/inspect"),
    ("GET", "/api/runs/{run_id}/question-context"), ("GET", "/api/runs/{run_id}/unknown"),
    # Why a turn stopped on its budget: the caller's own day row (hosts/account_day_limit.py), read only; and whether the
    # account's next run would start (the start gate's answer, read only): a builder sees the same notice as the owner
    ("GET", "/api/account/day-limit"), ("GET", "/api/account/payment"),
    ("POST", "/api/operations/{op_id}/resolve"), ("GET", "/api/approvals"), ("POST", "/api/approvals/{approval_id}"),
    ("GET", "/api/tasks"), ("PUT", "/api/tasks/{task_id}/state"),
    # A door's agent with the code sandbox: a person's files in and out
    ("POST", "/api/sessions/{session_id}/sandbox/files"), ("GET", "/api/sessions/{session_id}/sandbox/files"),
    ("DELETE", "/api/sessions/{session_id}/sandbox/files"), ("GET", "/api/sessions/{session_id}/sandbox/files/{path:path}"),
    # Home (one per account in v1: the owner and the builders share it), the inboxes, the staff's feedback
    ("GET", "/api/home"), ("POST", "/api/home/conversations"), ("GET", "/api/home/digest"), ("POST", "/api/home/runs"),
    ("GET", "/api/home/transcript"), ("GET", "/api/inbox"), ("GET", "/api/live-inbox"),
    ("POST", "/api/feedback/flag"), ("GET", "/api/feedback/review"), ("POST", "/api/feedback/review/drop"),
    ("GET", "/api/feedback/settings"), ("PUT", "/api/feedback/settings"),
    # Connections: a builder uses and adds the account's (owner's answer); removing or replacing one is building, not erasing
    ("GET", "/api/credential-steps"), ("GET", "/api/credentials"), ("GET", "/api/credentials/pasted"),
    ("PUT", "/api/credentials/{ref}"), ("DELETE", "/api/credentials/{ref}"), ("POST", "/api/credentials/{ref}/dedicated"),
    ("POST", "/api/credentials/{ref}/invite"), ("GET", "/api/credentials/{ref}/invites"),
    ("DELETE", "/api/credentials/invites/{invite_id}"), ("POST", "/api/credentials/{ref}/metadata"),
    ("POST", "/api/credentials/{ref}/test"), ("POST", "/api/credentials/{ref}/use"),
    ("GET", "/api/mcp-oauth/{name}"), ("POST", "/api/mcp-oauth/{name}/start"),
    # Knowledge (adding, removing a source, re-indexing)
    ("POST", "/api/knowledge/selections/pages"), ("POST", "/api/knowledge/selections/documents"),
    ("POST", "/api/knowledge/selections/removals"), ("GET", "/api/knowledge/jobs/{job_id}"),
    ("POST", "/api/knowledge/{workspace_id}/reindex"), ("GET", "/api/knowledge/{workspace_id}/reindex-jobs/{job_id}"),
    # Model providers: read them and choose an agent's model; the keys, endpoints and defaults are the owner's
    ("GET", "/api/providers"), ("GET", "/api/providers/catalog"), ("GET", "/api/providers/defaults"),
    ("GET", "/api/agents/{workspace_id}/model"), ("PUT", "/api/agents/{workspace_id}/model"), ("DELETE", "/api/agents/{workspace_id}/model"),
    ("GET", "/api/usage/summary"), ("GET", "/api/usage/export.csv"),
    # Workspaces
    ("GET", "/api/workspaces"), ("POST", "/api/workspaces"),
    ("POST", _WI + "/agent/runs"), ("GET", _WI + "/agent/runs/{run_id}"),
    ("GET", _WI + "/approval-rules"), ("POST", _WI + "/approval-rules"), ("POST", _WI + "/approval-rules/{rule_id}"),
    ("GET", _WI + "/blueprint"), ("GET", _WI + "/brain/activity"), ("GET", _WI + "/brain/runs/{run_id}"),
    ("GET", _WI + "/brain/transcript"),
    ("GET", _WI + "/conversations"), ("GET", _WI + "/conversations/numbers"), ("POST", _WI + "/conversations/raised-file"),
    ("GET", _WI + "/conversations/{source}/{session_id}"), ("POST", _WI + "/conversations/{source}/{session_id}/import"),
    ("GET", _WI + "/conversations/{source}/{session_id}/turns/{run_id}/calls"),
    ("POST", _WI + "/live-approvals/{approval_id}"), ("POST", _WI + "/live-unknown/{op_id}"), ("GET", _WI + "/live-notices"), ("PUT", _WI + "/live-notices"),
    ("PUT", _WI + "/name"),
    ("GET", _WI + "/quality"), ("GET", _WI + "/quality/cases"), ("POST", _WI + "/quality/evaluations"),
    ("GET", _WI + "/quality/starters"), ("GET", _WI + "/quality/weekly"), ("PUT", _WI + "/quality/weekly"),
    ("GET", _W + "/composition"), ("GET", _W + "/composition/audience"), ("PUT", _W + "/composition/audience"),
    ("GET", _W + "/composition/autopilot"), ("PUT", _W + "/composition/autopilot"),
    ("POST", _W + "/composition/build-card/refresh"), ("GET", _W + "/composition/profile"), ("PUT", _W + "/composition/profile"),
    ("GET", _W + "/composition/tags"), ("PUT", _W + "/composition/tags"),
    ("GET", _W + "/connect"), ("POST", _W + "/connections/introspect"), ("POST", _W + "/connections/test"),
    ("GET", _W + "/designer/autopilot"), ("POST", _W + "/designer/deliver"),
    ("GET", _W + "/designer/knowledge"), ("GET", _W + "/designer/knowledge/sources/{source_id}/text"),
    ("GET", _W + "/designer/live"), ("POST", _W + "/designer/live/start"), ("POST", _W + "/designer/live/stop"),
    ("POST", _W + "/designer/live/public-link"),
    ("GET", _W + "/designer/page-choice"), ("POST", _W + "/designer/pages/propose"), ("POST", _W + "/designer/receipt"),
    ("GET", _W + "/designer/review"), ("POST", _W + "/designer/review/approval"), ("POST", _W + "/designer/review/carried"),
    ("POST", _W + "/designer/review/copy-self-test"), ("POST", _W + "/designer/review/risk"),
    ("POST", _W + "/designer/sources/waive"),
    ("GET", _W + "/developer-keys"),   # listing only: making and deleting a key is the owner's
    ("GET", _W + "/eval"), ("GET", _W + "/events"), ("GET", _W + "/feedback"), ("POST", _W + "/feedback"),
    ("GET", _W + "/files/{path:path}"), ("PUT", _W + "/files/{path:path}"),
    ("GET", _W + "/improvement"), ("GET", _W + "/improvement/alerts"), ("GET", _W + "/improvement/history"),
    ("GET", _W + "/improvement/{task}/versions/{candidate_id}"), ("POST", _W + "/improvement/{task}/versions/{candidate_id}"),
    ("POST", _W + "/improvement/{task}/versions/{candidate_id}/round"),
    ("GET", _W + "/next"), ("GET", _W + "/project"), ("GET", _W + "/purpose"), ("POST", _W + "/purpose"),
    ("GET", _W + "/sample-world"), ("GET", _W + "/sessions/{session_id}/mode"), ("PUT", _W + "/sessions/{session_id}/mode"),
    ("GET", _W + "/spec-diffs"), ("GET", _W + "/spec-diffs/{diff_id}"), ("GET", _W + "/spec/current"),
    ("POST", _W + "/spec/rollback"), ("GET", _W + "/spec/v{version}"), ("GET", _W + "/status"), ("GET", _W + "/telemetry"),
    ("GET", _W + "/tools"), ("GET", _W + "/tools/execution-tasks"), ("POST", _W + "/tools/{name}/sandbox-test"),
    ("GET", _W + "/vault"), ("POST", _W + "/vault/secrets"), ("POST", _W + "/vault/secrets/{name}/revoke"),
    ("POST", _W + "/vault/secrets/{name}/rotate"),
    # Webhooks: a builder manages them; a signing secret they were shown stays valid after they leave until the owner rotates it
    ("GET", _W + "/webhooks"), ("POST", _W + "/webhooks"), ("PATCH", _W + "/webhooks/{trigger_id}"),
    ("DELETE", _W + "/webhooks/{trigger_id}"), ("POST", _W + "/webhooks/{trigger_id}/secret"),
})

OWNER_ONLY_ROUTES: frozenset[tuple[str, str]] = frozenset({
    # The team's people: inviting, removing and changing a role (the handler's `owner_of` refuses anyone else too)
    ("POST", "/api/account/team/invites"), ("DELETE", "/api/account/team/{person}"), ("PATCH", "/api/account/team/{person}"),
    # Deleting a workspace (and its preview), copies and offers (an offer is matched to the owner's email), the agent leaving the account
    ("GET", _W + "/deletion"), ("DELETE", _W),
    ("POST", _W + "/copies"), ("POST", _W + "/copies/preview"), ("GET", "/api/copy-offers"), ("GET", "/api/copy-offers/{offer_id}"),
    ("POST", "/api/copy-offers/{offer_id}/accept"), ("POST", "/api/copy-offers/{offer_id}/decline"),
    ("POST", "/api/copy-offers/{offer_id}/revoke"),
    ("POST", _W + "/export"), ("GET", _W + "/designer/download"), ("POST", _W + "/designer/download/build"),
    ("GET", _W + "/designer/download/file"),
    # Developer keys (a raw secret that spends the account's budget) and the account's model provider keys, endpoints and defaults
    ("POST", _W + "/developer-keys"), ("DELETE", _W + "/developer-keys/{key_id}"),
    ("PUT", "/api/providers/{provider_id}/key"), ("DELETE", "/api/providers/{provider_id}/key"), ("PUT", "/api/providers/defaults"),
    ("POST", "/api/providers/test"), ("POST", "/api/providers/ollama/discover"),
    # The deployment's operator: policy and the admin area
    ("POST", "/api/policy/revisions"),
    ("GET", "/api/admin/agent-copies"), ("POST", "/api/admin/agent-copies/{copy_id}/erase"), ("GET", "/api/admin/budget-caps"),
    ("PUT", "/api/admin/budget-caps"), ("GET", "/api/admin/inbox"), ("GET", "/api/admin/models"), ("GET", "/api/admin/people"),
    ("POST", "/api/admin/people"), ("PATCH", "/api/admin/people/{person}"), ("DELETE", "/api/admin/people/{person}"),
    ("GET", "/api/admin/system"), ("GET", "/api/admin/tenants"), ("GET", "/api/admin/overview"),
    ("GET", "/api/admin/spend-today"),
    ("GET", "/api/admin/workspaces/{workspace_id}/transcripts/brain"), ("GET", "/api/admin/workspaces/{ws_id}/detail"),
    ("GET", "/api/admin/workspaces/{ws_id}/events"),
    ("GET", "/api/admin/brain-skills"), ("GET", "/api/admin/brain-skills/versions/{pin}"),
    ("POST", "/api/admin/brain-skills/validate"), ("POST", "/api/admin/brain-skills"), ("PUT", "/api/admin/brain-skills/set"),
    # The Models and keys page's provider keys (hosts/admin_keys.py)
    ("GET", "/api/admin/keys"), ("PUT", "/api/admin/keys/{ref:path}"), ("DELETE", "/api/admin/keys/{ref:path}"),
    ("POST", "/api/admin/keys/{ref:path}/restore"), ("POST", "/api/admin/keys/{ref:path}/test"),
    # The Models and keys page's model routing (hosts/admin_routing.py)
    ("GET", "/api/admin/routing"), ("PUT", "/api/admin/routing"), ("POST", "/api/admin/routing/restore"),
    ("POST", "/api/admin/routing/test"),
    # Machine routes: a token, the platform's gateway or the deployer, never a person in Studio (with a delivery file)
    ("GET", "/v1/models"), ("POST", "/v1/chat/completions"), ("POST", "/v1/feedback"),
    ("GET", "/api/conversations"), ("GET", "/api/conversations/numbers"), ("GET", "/api/conversations/{session_id}"),
    ("GET", "/api/conversations/{session_id}/turns/{run_id}/calls"),
    ("GET", "/api/staff-desk"), ("GET", "/api/staff-desk/rules"), ("POST", "/api/staff-desk/rules"),
    ("POST", "/api/staff-desk/rules/{rule_id}"), ("POST", "/api/staff-desk/unknown/{op_id}"), ("POST", "/api/hook-starts"),
    ("GET", "/api/email-relay/outbox"), ("POST", "/api/email-relay/outbox/{key}"),
    ("GET", "/api/mcp-token/asks"), ("POST", "/api/mcp-token/asks/{key}"),
    # The agent appliance's owner (no Google sign-in there)
    ("GET", "/api/owner/state"), ("POST", "/api/owner/setup"), ("POST", "/api/owner/login"), ("POST", "/api/owner/logout"),
    ("POST", "/api/owner/passphrase"), ("GET", "/api/owner/keys"), ("POST", "/api/owner/keys"), ("DELETE", "/api/owner/keys/{key_id}"),
    ("GET", "/api/owner/models"), ("PUT", "/api/owner/models/keys/{provider}"), ("DELETE", "/api/owner/models/keys/{provider}"),
    ("POST", "/api/owner/models/test"), ("PUT", "/api/owner/models/roles/{role}"),
    ("GET", "/api/owner/console/overview"), ("GET", "/api/owner/console/usage"), ("GET", "/api/owner/console/usage.csv"),
    ("GET", "/api/owner/console/tools"), ("GET", "/api/owner/console/runs/{run_id}"), ("GET", "/api/owner/console/events"),
    ("GET", "/api/owner/console/knowledge"), ("GET", "/api/owner/console/quality"), ("POST", "/api/owner/console/flag"),
    ("GET", "/api/owner/console/flags"), ("GET", "/api/owner/console/flags.jsonl"), ("GET", "/api/owner/console/channels"),
    ("GET", "/api/owner/console/system"), ("POST", "/api/owner/console/backups"), ("GET", "/api/owner/console/backups/{name}"),
    ("POST", "/api/owner/console/restore"),
})

NO_SESSION_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/healthz"),
    ("GET", "/api/auth/session"), ("GET", "/api/auth/google/start"), ("GET", "/api/auth/google/callback"), ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/qa"),   # the operator's QA sign-in (identity.google.qa_people): it starts a session, as the callback does
    ("GET", "/api/mcp-oauth/callback"), ("GET", "/api/mcp-oauth/client-metadata.json"),
    ("POST", "/api/hooks/{trigger_id}"), ("GET", "/c/{token}"), ("POST", "/c/{token}"), ("POST", "/c/{token}/test"),
    ("GET", "/internal/byok-egress/{workspace_id}/{provider_id}/{subpath:path}"),
    ("POST", "/internal/byok-egress/{workspace_id}/{provider_id}/{subpath:path}"),
    ("GET", "/api/internal/usage"), ("GET", "/api/openapi.json"), ("GET", "/api/docs"), ("GET", "/api/docs.js"),
    # The public chat page and widget of a served agent (`/widget/v1`), and the platform's public door to live agents (`/agents/{slug}`)
    ("GET", "/widget/v1/config"), ("POST", "/widget/v1/session"), ("POST", "/widget/v1/messages"), ("GET", "/widget/v1/runs/{run_id}"),
    ("POST", "/widget/v1/runs/{run_id}/contact"), ("POST", "/widget/v1/runs/{run_id}/checkin"),
    ("POST", "/widget/v1/runs/{run_id}/cancel"), ("GET", "/widget/v1/runs/{run_id}/events"), ("POST", "/widget/v1/feedback"),
    ("GET", "/agents/{slug}/assets/{name}"), ("GET", "/agents/{slug}/chat"), ("GET", "/agents/{slug}/theme-init.js"),
    ("GET", "/agents/{slug}/widget.js"), ("GET", "/agents/{slug}/widget/v1/config"), ("POST", "/agents/{slug}/widget/v1/{call}"),
    ("POST", "/agents/{slug}/widget/v1/conversations/{conversation_id}/files"),
    ("DELETE", "/agents/{slug}/widget/v1/conversations/{conversation_id}/files"),
    ("GET", "/agents/{slug}/widget/v1/runs/{run_id}"), ("GET", "/agents/{slug}/widget/v1/runs/{run_id}/events"),
    ("POST", "/agents/{slug}/widget/v1/runs/{run_id}/cancel"), ("POST", "/agents/{slug}/widget/v1/runs/{run_id}/checkin"),
    ("POST", "/agents/{slug}/widget/v1/runs/{run_id}/contact"),
    ("POST", "/agents/{slug}/v1/chat/completions"), ("GET", "/agents/{slug}/v1/models"), ("GET", "/agents/{slug}/v1/runs/{run_id}"),
    *((method, path) for method in ("GET", "POST", "PUT", "PATCH", "DELETE")
      for path in ("/agents/{slug}/mcp", "/agents/{slug}/v1", "/agents/{slug}/v1/{rest:path}", "/agents/{slug}/{rest:path}")),
    ("*", "/mcp"),   # the MCP server of a delivery file: a Starlette route for every method, its own bearer check
})


def route_of(request: Any) -> tuple[str, str] | None:
    """The `(method, route template)` FastAPI matched for `request`, or `None` when it cannot be read. The template is the full
    path of the route as `fastapi.routing.iter_route_contexts` gives it: the included router's effective route when there is one,
    else the matched route's own path (pinned FastAPI 0.162: `scope["fastapi"]["effective_route_context"]`, `scope["route"]`)."""
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None
    if not _top_level(scope):
        return None   # a mounted sub-application's inner template is not this app's route: unreadable, so a builder is refused
    context = (scope.get("fastapi") or {}).get("effective_route_context") if isinstance(scope.get("fastapi"), dict) else None
    template = getattr(context, "path", None)
    if not isinstance(template, str):
        template = getattr(scope.get("route"), "path", None)
    method = scope.get("method")
    if not isinstance(template, str) or not isinstance(method, str):
        return None
    return method.upper(), template


# The billing routes a builder may use, the billing a host plugin brings (`hosts/services.py`): the account's balance, which Studio reads at `GET /api/billing/status`. Every other billing route (checkout, plan
# changes, the portal and the rest) is the owner's, like any route not listed; a billing plugin may open more of its
# own with `allow_builders`. `create_app` opens these whenever the host has billing.
BILLING_BUILDER_ROUTES: frozenset[tuple[str, str]] = frozenset({("GET", "/api/billing/status")})


def _top_level(scope: dict) -> bool:
    """Whether the request is served by the top-level app's own routes, not by an app mounted inside it (`app.mount(prefix, sub)`).
    Starlette gives a mounted app its own `scope["app"]` and an `app_root_path`, while `scope["router"]` stays the outer app's
    router; the inner route's template lacks the mount prefix, so it could equal a listed one. Fail closed: anything else is not."""
    app = scope.get("app")
    return "app_root_path" not in scope and app is not None and scope.get("router") is getattr(app, "router", None)


def allow_builders(app: Any, method: str, template: str) -> None:
    """A host plugin's opt-in, at mount time: builders may use `method template` of `app` (`template` as `route_of` reads it). A
    plugin route not opted in is owner-only for builders."""
    extra = getattr(app.state, "builder_routes", None)
    if extra is None:
        extra = app.state.builder_routes = set()
    extra.add((method.upper(), template))


def builder_may(request: Any) -> bool:
    """Whether a builder may reach the route `request` matched: listed in `BUILDER_ROUTES` or opted in by a plugin. A request whose
    route cannot be read is refused."""
    found = route_of(request)
    if found is None:
        return False
    if found in BUILDER_ROUTES:
        return True
    app = (request.scope or {}).get("app")
    extra = getattr(getattr(app, "state", None), "builder_routes", None)
    return extra is not None and found in extra
