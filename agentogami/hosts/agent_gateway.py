"""The platform's public door to a live agent: `https://<platform>/agents/<slug>/v1/...` (phase 1). An authenticating proxy: the app checks the key, applies the key's
limits and counts, and calls the agent's own chat-page container over the internal ingress network. Each agent keeps its own
container, database and vault; nothing here serves an agent in-process.

**The allowlist** (anything else under `/agents/<slug>/` is the same 404 and nothing is forwarded):

| Public | Forwarded to the agent as |
|---|---|
| `GET  /agents/<slug>/v1/models` | `GET /v1/models` |
| `POST /agents/<slug>/v1/chat/completions` | `POST /v1/chat/completions` |
| `GET  /agents/<slug>/v1/runs/<run_id>` | `GET /api/runs/<run_id>` |
| `POST /agents/<slug>/mcp` | `POST /mcp` (phase 2: the agent's MCP server; only an agent whose state says `mcp`) |

`GET` and `DELETE` on `/agents/<slug>/mcp` are `405` (`Allow: POST`; nothing is read or forwarded). A request to `/mcp` whose `Origin`
is of another host than the platform's is `403` before anything else; its 401 carries `WWW-Authenticate: Bearer realm="agentogami"` when no bearer token came and
`Bearer realm="agentogami", error="invalid_token"` when a token came that does not hold (RFC 6750); a `tools/call` of `ask` is a run-starting call
(30 a minute) and, with `get_run` when it asks to wait (`wait_s` other than 0), holds a connection for up to 60 s, so both count against the 4 in flight;
every other MCP message is a plain request. A body nested too deeply to read is 400 `invalid_json`.

**The order of checks** (each refusal is OpenAI's error envelope):

1. 10 failed authentications a minute per address (OBSERVED, `owner_access`): the 11th failure from an address, and every failure
   after it until the window passes, is a 429 instead of the 401. A key that VERIFIES is never refused for it (behind a tunnel callers
   may share one address: a stranger's bad keys must not lock the others out);
2. the key is `Authorization: Bearer alk_...` and nothing else (a key in the query string, a malformed key or one whose CRC32 checksum
   fails is refused here, with no database read);
3. one database read by the key's sha256: an unknown key, a revoked key, a key of another agent and an unknown slug are ONE answer:
   401 `invalid_api_key`, byte for byte (nothing says which). Revocation is immediate: no cache;
4. the agent: `internal` is 403 `internal_agent`; not served now, or served before the gateway (no `upstream`), is 503
   `agent_unavailable` with `Retry-After: 30`;
4a. (B5), billing on only: a run-starting call (a chat call, an MCP `ask`) while the agent's owner is out of credits (available
   `<= 0`, not comped; read at most every 30 s per owner, the billing object's `owner_pause`) is 402 `agent_paused`, "This agent is paused."
   The same answer with code `plan_required` when the owner's plan has no live agents at all (Free, after a cancel or a downgrade; a
   partial downgrade keeps serving)
   (MCP: the tool's `isError` result with that code). `/v1/models`, `/v1/runs/<id>` and every other MCP message are served as before;
   the pause lifts by itself once the balance is positive again;
5. the agent's own cap (before the key's, so it costs the key nothing): at most `UPSTREAM_CONCURRENT` calls in flight to one agent, any key, any
   kind: 429 `agent_busy` with `Retry-After`. Each agent has a pool of its own (`UPSTREAM_CONNECTIONS`), so a saturated agent starves no other;
6. the key's limits: 120 requests a minute, 30 run-starting calls a minute and 4 long calls in flight at once: 429 with `Retry-After` and
   `X-RateLimit-Limit`, `-Remaining`, `-Reset`;
7. billing on only, last (once the call holds its slots, so nothing refused above is counted): a run-starting call to an agent that runs
   on its owner's own provider key passes only within the hosted runs of the owner's plan (`byok_runtime.ByokRunGate`): 402
   `byok_run_limit_reached` or `byok_not_in_plan` (the paused sentence; MCP: the tool's `isError` result). A visitor's message is
   checked the same way.

**What reaches the agent.** The method and path above, a body, and only these request headers: `Content-Type`, `Accept`,
`Idempotency-Key`, `X-Agentogami-Session`, `X-Agentogami-Voice`, `User-Agent`, plus the two assertions (`X-Agentogami-Gateway`
with the agent's own secret, `HMAC-SHA256(AGENTOGAMI_SECRET_DEVELOPER_GATEWAY, workspace_id)`, and `X-Agentogami-Key` with the key's 12-hex id). Cookies,
`Authorization` (the agent never sees the key), `X-Forwarded-*`, `CF-*` and every other inbound `X-Agentogami-*` are dropped; the query
string is never forwarded. The upstream must match `^http://[a-z][a-z0-9-]{0,62}:8080$`, no environment proxy is used and no
redirect is followed. The answer is streamed without buffering; 5 s to connect, 150 s without a byte. An upstream 401, 407 or
redirect is the agent's misconfiguration and becomes 503 `agent_unavailable` (the agent's own text is not the caller's).

**The visitor's door.** A live customer agent's own chat page and widget, for anonymous visitors: no key, the agent's own
visitor token (`hosts/delivery_widget.py`). Only these paths, each forwarded to the same path on the agent; anything else is the 404 above:

| Public | Methods |
|---|---|
| `/agents/<slug>/chat`, `/agents/<slug>/theme-init.js` | `GET` (the page and the script it loads first) |
| `/agents/<slug>/assets/<file>` | `GET`; `<file>` one name of letters, digits, `_`, `-` and dots between them, ending `.js`, `.css` or `.woff2` (the built page's own files) |
| `/agents/<slug>/widget.js` | `GET` (the script a client's site loads) |
| `/agents/<slug>/widget/v1/config` | `GET`, `OPTIONS` |
| `/agents/<slug>/widget/v1/session`, `.../messages`, `.../feedback` | `POST`, `OPTIONS` |
| `/agents/<slug>/widget/v1/runs/<run_id>`, `.../runs/<run_id>/events` | `GET`, `OPTIONS` |
| `/agents/<slug>/widget/v1/runs/<run_id>/cancel` | `POST`, `OPTIONS` (the visitor's Stop; the agent cancels only the visitor's own run) |
| `/agents/<slug>/widget/v1/runs/<run_id>/contact` | `POST`, `OPTIONS` (how to reach the visitor of a hand-off; the agent stores it only for the visitor's own run) |
| `/agents/<slug>/widget/v1/runs/<run_id>/checkin` | `POST`, `OPTIONS` (the visitor's "Did you get your answer?"; the agent records it only for the visitor's own run) |
| `/agents/<slug>/widget/v1/conversations/<id>/files` | `POST`, `DELETE`, `OPTIONS` (a visitor's document, only on an agent whose owner turned files on: any other agent answers 404 itself; hosts/widget_uploads.py) |

The checks, in order (and its security reviews of b6f87a9d and 7eb22a07):
0. only behind the trusted proxy (`AGENTOGAMI_TRUST_PROXY=1`): without it every visitor is the proxy's one address, so the door is closed
   (503) rather than shared by everyone;
1. per visitor (the real caller from the trusted proxy, an IPv6 one as its /64, a header that is no address as the connection's peer),
   before the database is read: 10 slugs a minute that name nothing (an unknown, retired, internal or stand-in agent; the
   failed-authentication value), then 429 until the window passes; 120 widget calls a minute; and `PAGES_PER_MINUTE` page and file
   requests, at most `PAGES_IN_FLIGHT` at once (a file past them waits up to `PAGE_WAIT_S` for a slot rather than a 429
   that would leave the page blank; their slug's address is read at most every `SLUG_CACHE_S`). A whole IPv6 /48 has
   ceilings of ten callers' worth of each (`MISSES_PER_48`, `VISITS_PER_48`, `PAGES_PER_48`) and reads at most `LOOKUPS_PER_48`
   different unknown slugs at once. 429 with `Retry-After`. Each table holds `delivery_limits.MAX_KEYS` live callers and is pruned of quiet ones first;
   past that, the slugs-that-name-nothing count records no new caller, so the database reads are then bounded only by the slug cache
   (no Cloudflare rate rule exists on `/agents/*`, owner 2026-11-06: these limits are the only ones), and the other limits let a new caller through uncounted (the per-agent caps hold);
2. the slug's address: an unknown or retired one and an internal agent's are a plain 404: no public chat exists. so is
   one whose client has not turned the public link on (`agent_addresses.public_chat`; an address made before was kept on);
3. the agent served on the ingress with the platform's current gateway secret AND accepting a session from the platform's own page (the
   origin Go live adds, golive._ensure; an agent served before needs a Stop and a Start), else 503 with `Retry-After`; then the
   served version proven not a stand-in (`_proof`, live_fact's rule as far as the deployer's state proves it): a stand-in is 404,
   unproven 503;
4. a message (`POST .../messages`, the only call that starts a run) while the owner is paused: 402;
5. the agent's visitors hold at most `VISITOR_CONCURRENT` (30) of its `UPSTREAM_CONCURRENT` (40) calls in flight, so its developer keys
   always keep the rest, and its page and file requests at most `PAGE_CONCURRENT` (10) of those (a file past them waits, as above), so its widget calls keep 20; one address holds at most `VISITOR_STREAMS` (4, a key's runs in flight) answer streams (`.../events`). 429.
A refusal of a widget call after the agent is known carries `Access-Control-Allow-Origin` for a site the agent's widget allows, so the
widget can tell "paused" or "busy". The agent's own limits apply too (sessions, messages and ratings per address,
`hosts/delivery_limits.py`): the visitor's address reaches it as `X-Agentogami-Visitor` (only a real IP address or IPv6 /64), beside the
agent's own `X-Agentogami-Gateway`, which the agent alone verifies.

What passes. A call to the page and its files carries only `Accept`, `User-Agent`, `If-None-Match` and `If-Modified-Since`; its answer
passes `ETag` and `Last-Modified` only when the agent answered 200 or 304 (any other answer is the platform's plain 404 or 503), with the
type taken from the file's name (`chat` HTML, `.js`, `.css`, `.woff2`), never the agent's, and the page's own policy (`CHAT_PAGE_CSP`:
scripts, styles, fonts and calls of its own origin only, framed by nothing; `nosniff`; for `widget.js`, `WIDGET_SCRIPT_HEADERS`). A widget
call carries `Content-Type`, `Accept`, `User-Agent`, `Origin` (the widget's own check of the site), `Last-Event-ID`, the two CORS preflight
headers and `Authorization` only when it is the agent's visitor token (`Bearer wst1.`); its answer must be `application/json` or
`text/event-stream` (anything a browser could render or run on the platform's origin is 503 `agent_unavailable`) and passes
`Content-Type`, `Retry-After`, `WWW-Authenticate` (the agent's 401 tells the page to start a new session) and the agent's CORS headers.
Every answer of the API and visitor doors, and every refusal of the gateway, carries `API_HEADERS` (a policy that runs nothing,
`nosniff`, no framing, no referrer). Cookies, a developer key, every forwarding header and every inbound `X-Agentogami-*` are dropped, the
query string is never forwarded and the platform's body cap holds (`hosts/api.py:_Guard`). A refusal of the page or a file is plain text.

**The team door.** A live team (internal) agent's team chat, Studio's `/workspaces/<id>/chat`: `/api/workspaces/<id>/team-chat/
widget/v1/...`, the same calls as the visitor's door, each behind the person's Studio sign-in and `AgentGateway.team`'s checks (a person
of the agent's account; the agent served for it). The agent gets its gateway secret and the member's opaque name and checks both
(`delivery_widget.WidgetGate.team_member`); it never sees the Studio token or a cookie.

**Counts.** Requests served and refused are added in memory and flushed to `developer_key_days` every `FLUSH_S` seconds (and at
shutdown, `serve`'s exit stack), through policy's writer. A failed flush keeps the counts for the next one.

Benchmark: Hermes `gateway/platforms/api_server.py` (`_check_auth`, `_openai_error`, the body cap, `X-Accel-Buffering: no`) and its
`ArtifactRateLimiter` (the sliding window: `hosts/delivery_limits.RateLimiter`); the appliance owner's key check
(`hosts/owner_access.py`: a failed-login limit per address, a revoked key refused on its next request; here only failures are limited, never a key that verifies); MCP Python SDK
`auth/middleware/bearer_auth.py` (one generic 401). Numbers: docs/REFERENCE-PARAMETERS.md, "Developer platform". Hermes
`gateway/platforms/api_server.py` (`/p/<profile>/...`: a path prefix per served profile on one listener, an unknown prefix a 404 and
never the default's; `_SECURITY_HEADERS` (L827-833) put on EVERY response by `security_headers_middleware` (L875-880) with
`setdefault`, so a handler's own header wins: ours are `API_HEADERS` on every API, visitor and refusal answer, and a page answer's policy
REPLACES the agent's, which never sets it) and `shared_ingress.dispatch_profile_ingress` (a path no adapter of
that profile serves is a 404); opencode's share page (`packages/function/src/api.ts`: the public address built from the configured
domain, never the request's host).
"""
from __future__ import annotations

import asyncio
import hashlib
import contextlib
import json
import logging
import ipaddress
import re
import time
from collections.abc import AsyncIterator, Callable
from datetime import date, datetime, timezone
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse

from agentogami.contracts import Scope, StateUnavailable
from agentogami.hosts.delivery_limits import RateLimiter, client_address, trust_proxy
from agentogami.hosts.delivery_widget import SESSION_PREFIX
from agentogami.hosts.developer_keys import (CONCURRENT_RUNS, FAILED_AUTH_PER_MINUTE, KEY_PREFIX, REQUESTS_PER_MINUTE, RUNS_PER_MINUTE,
                                           GatewayConfig, checksum_ok, key_digest)
from agentogami.hosts.developer_gateway import MCP_WWW_AUTHENTICATE, MCP_WWW_AUTHENTICATE_NO_TOKEN, origin_allowed
from agentogami.hosts.golive_spool import UPSTREAM
from agentogami.hosts.delivery import normalize_origin
from agentogami.hosts.ui_files import WIDGET_SCRIPT_HEADERS
from agentogami.kernel.policy.developer_keys import add_usage, address_by_slug, find_key

__all__ = ["PAUSED_MESSAGE", "AgentGateway", "agent_gateway_router", "mount_gateway", "paused", "team_chat_router"]

logger = logging.getLogger(__name__)

WINDOW_S = 60.0
FLUSH_S = 10.0                 # NET-NEW: the Connect panel's counts may lag by this much; a crash loses at most this much
UNAVAILABLE_RETRY_S = 30       # NET-NEW: a starting agent takes about this long to come back
CONCURRENCY_RETRY_S = 5        # NET-NEW: a run in flight rarely ends sooner
UPSTREAM_CONCURRENT = 40       # NET-NEW: calls in flight to ONE agent, any key, any kind. Well below its own pool (UPSTREAM_CONNECTIONS), so a saturated agent is answered 429 `agent_busy` by us and never starves its pool, let alone another agent's. Ten keys at the four-at-once rule fill it
UPSTREAM_CONNECTIONS = 50      # NET-NEW: sockets of ONE agent's pool (a client per upstream, so one agent cannot exhaust another's); a little over UPSTREAM_CONCURRENT
CONNECT_S, IDLE_S, WRITE_S = 5.0, 150.0, 30.0   # NET-NEW: a container on the same host answers at once; 150 s is the agent's longest silence we wait for. Cloudflare cuts a request silent for 100 s, so the deployer gives a platform-served agent an answer deadline of 90 s (`openai_timeout_s`): its own 202 `working` answer comes first
PASSED_REQUEST_HEADERS = ("content-type", "accept", "idempotency-key", "x-agentogami-session", "x-agentogami-voice", "user-agent")
MCP_REQUEST_HEADERS = ("mcp-protocol-version",)   # phase 2: the MCP transport reads it (the SDK refuses a version it does not know)
PASSED_RESPONSE_HEADERS = ("content-type", "x-agentogami-run-id", "retry-after")
GATEWAY_HEADER, KEY_HEADER = "X-Agentogami-Gateway", "X-Agentogami-Key"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_RUN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CONVERSATION = re.compile(r"^[0-9a-f]{16,32}$")   # a visitor's conversation id, as the agent reads it (delivery_widget._CONVERSATION)
_FORWARDED = {"models": ("GET", "/v1/models"), "chat": ("POST", "/v1/chat/completions"), "mcp": ("POST", "/mcp")}
# The visitor's door (the module docstring's second table)
VISITOR_HEADER = "X-Agentogami-Visitor"
VISITOR_REQUEST_HEADERS = ("content-type", "accept", "user-agent", "origin", "last-event-id", "access-control-request-method",
                           "access-control-request-headers")
VISITOR_RESPONSE_HEADERS = ("content-type", "retry-after", "www-authenticate", "access-control-allow-origin",
                            "access-control-allow-methods", "access-control-allow-headers", "access-control-max-age", "vary")
FILE_REQUEST_HEADERS = ("accept", "user-agent", "if-none-match", "if-modified-since")
# The team door. The browser's own headers that pass (never its Origin: the platform's page is the one the agent accepts), and
# the header the team chat page carries its visitor token in (its `Authorization` is the person's Studio sign-in, which stays here)
TEAM_REQUEST_HEADERS = ("content-type", "accept", "user-agent", "last-event-id")
TEAM_TOKEN_HEADER = "x-agentogami-visitor-token"
FILE_RESPONSE_HEADERS = ("etag", "last-modified")   # the type comes from the file's name (FILE_TYPES), never from the agent
VISITOR_TOKEN = "Bearer " + SESSION_PREFIX       # the agent's own visitor token; any other Authorization is not the agent's to see
# The built chat page's own files are .js, .css and .woff2 (ui/dist/assets, vite.config.ts): nothing else is served from the agent
_ASSET = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.(?:js|css|woff2)$")
FILE_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".woff2": "font/woff2"}
PAGE_TYPE = "text/html; charset=utf-8"
# What a visitor's widget call may answer with: data a page reads, never a document a browser would render or run on our origin
VISITOR_TYPES = frozenset({"application/json", "text/event-stream"})
UNAVAILABLE_MESSAGE = "This agent is not available right now. Try again in a moment."
# Its owner stopped it: waiting will not bring it back, so a visitor is sent to the business instead (no Retry-After). The chat page's
# own answers are in the visitor's language when it is Persian (`_persian`); the widget's JSON stays English, its page words its own.
STOPPED_MESSAGE = "This agent is not available. Please contact the business directly."
PAGE_SENTENCES = {
    "unavailable": {"en": UNAVAILABLE_MESSAGE, "fa": "این دستیار اکنون در دسترس نیست. چند لحظه دیگر دوباره امتحان کنید."},
    "stopped": {"en": STOPPED_MESSAGE, "fa": "این دستیار در دسترس نیست. لطفاً مستقیماً با کسب‌وکار تماس بگیرید."},
}
# Ported from hermes-agent@0a374d16 gateway/platforms/api_server.py:_SECURITY_HEADERS (L827-833), with changes: `sandbox` added, and
# Permissions-Policy and HSTS left to the platform's own front (Cloudflare, nginx). Every answer of the API and visitor doors and every
# refusal of the gateway carries them: a JSON answer or a refusal is never a document that runs.
API_HEADERS = (("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; sandbox"), ("X-Content-Type-Options", "nosniff"),
               ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"))
# The chat page and its files (the platform's own build, on the agent's read-only mount): its scripts, styles, fonts and calls are
# all its own origin's; it frames nothing and is framed by nothing (the widget draws in a shadow root on the client's page, not a frame).
CHAT_PAGE_CSP = ("default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
                 "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
PAGE_ANSWER_HEADERS = (("Content-Security-Policy", CHAT_PAGE_CSP), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                       ("Referrer-Policy", "no-referrer"))
VISITOR_CONCURRENT = 30   # NET-NEW: of an agent's UPSTREAM_CONCURRENT 40 calls in flight, at most 30 are its visitors'; its developer keys keep 10
VISITOR_STREAMS = CONCURRENT_RUNS   # REFERENCE-PARAMETERS "Runs in flight per key" (4): one visitor address's answer streams at once
PAGES_PER_MINUTE = 600    # NET-NEW: one address's page and file requests a minute, about 60 loads of the chat page (ten files each)
PAGE_CONCURRENT = 10      # NET-NEW: of an agent's VISITOR_CONCURRENT, at most this many are page and file requests (the widget keeps 20)
VISITS_PER_48 = 10 * REQUESTS_PER_MINUTE   # NET-NEW: a whole IPv6 /48's widget calls a minute, ten callers' worth (round 3, 2)
MISSES_PER_48 = 10 * FAILED_AUTH_PER_MINUTE   # NET-NEW: a whole IPv6 /48's slugs that name nothing a minute, ten callers' worth (round 4, 1)
PAGES_PER_48 = 10 * PAGES_PER_MINUTE       # NET-NEW: a whole IPv6 /48's page and file requests a minute, ten callers' worth (round 4, 2)
LOOKUPS_PER_48 = 2        # NET-NEW: reads of slugs not yet known in flight per IPv6 /48 (round 4, 2: a burst cannot run ahead of the miss count)
PAGES_IN_FLIGHT = 4       # NET-NEW: one caller's page and file requests in flight (round 4, 3: of the agent's PAGE_CONCURRENT 10)
PAGE_WAIT_S = 15.0        # NET-NEW: how long a page file waits for a free slot (its caller's or the agent's) before its 429
SLUG_CACHE_S = 30         # NET-NEW: a slug's address is read again after this long (so a retired agent's page goes within it)
SLUG_CACHE_MAX = 4096     # NET-NEW: slugs remembered at once; a full table remembers no new one (each then costs a read, still limited)
MAX_VISITOR_ADDRESS = 64  # NET-NEW: the longest address `client_address` writes (an IPv6 /64 in full is 43 characters)


# Ported from hermes-agent@0a374d16 gateway/platforms/api_server.py:_openai_error (L933), with changes: the same envelope as
# hosts/delivery_openai.py (`param` always present), `Cache-Control: no-store`, and a fixed message per refusal.
def envelope(status: int, message: str, *, kind: str, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    """OpenAI's error envelope (Hermes `_openai_error`); the gateway's own answers all use it."""
    return JSONResponse({"error": {"message": message, "type": kind, "param": None, "code": code}}, status_code=status,
                        headers={"Cache-Control": "no-store", **dict(API_HEADERS), **(headers or {})})


def unauthorized(mcp: bool = False, token: bool = True) -> JSONResponse:
    """THE 401: the same body for a missing, malformed, unknown, revoked or another agent's key and for an unknown slug. On `/mcp` the
    challenge follows RFC 6750: a request that carried no bearer token gets `Bearer realm="agentogami"` (no `error`), one that carried
    a token that does not hold gets `error="invalid_token"`. The difference tells a caller nothing it did not send."""
    return envelope(401, "Invalid API key", kind="authentication_error", code="invalid_api_key",
                    headers={"WWW-Authenticate": ((MCP_WWW_AUTHENTICATE if token else MCP_WWW_AUTHENTICATE_NO_TOKEN) if mcp else "Bearer")})


def mcp_calls(body: bytes) -> tuple[bool, bool] | None:
    """(starts a run, holds a connection open) for an MCP message or a batch of them, or `None` when the body is too deeply nested to
    read (a bad request). A `tools/call` of `ask` starts a run (the 30 a minute) and holds the connection while it waits (up to 50 s);
    a `tools/call` of `get_run` holds it too when it asks to wait (`wait_s` other than 0, up to 60 s) but costs no run. Anything
    unreadable is a plain request: the agent refuses it and nothing runs."""
    try:
        payload = json.loads(body)
    except RecursionError:
        return None
    except ValueError:
        return False, False
    asks = long = False
    for item in (payload if isinstance(payload, list) else [payload]):
        if not (isinstance(item, dict) and item.get("method") == "tools/call" and isinstance(item.get("params"), dict)):
            continue
        name, arguments = item["params"].get("name"), item["params"].get("arguments")
        if name == "ask":
            asks = long = True
        elif name == "get_run" and isinstance(arguments, dict) and arguments.get("wait_s", 0) not in (0, None):
            long = True
    return asks, long


def starts_a_run(body: bytes) -> bool:
    """Whether an MCP message (or a batch) asks the agent for an answer: a `tools/call` of `ask` (see `mcp_calls`)."""
    return bool((mcp_calls(body) or (False, False))[0])


def not_found() -> JSONResponse:
    return envelope(404, "Not found", kind="invalid_request_error", code="not_found")


def unavailable(headers: dict[str, str] | None = None) -> JSONResponse:
    return envelope(503, UNAVAILABLE_MESSAGE, kind="server_error", code="agent_unavailable",
                    headers={"Retry-After": str(UNAVAILABLE_RETRY_S), **(headers or {})})


def plain(status: int, message: str, headers: dict[str, str] | None = None) -> PlainTextResponse:
    """A refusal of the chat page or one of its files, for a person's browser: a sentence, not a JSON envelope."""
    return PlainTextResponse(message, status_code=status, headers={"Cache-Control": "no-store", **dict(API_HEADERS), **(headers or {})})


def page_not_found() -> PlainTextResponse:
    return plain(404, "Not found")


# The chat page of an address that names nothing a visitor may use (unknown, retired, internal, a stand-in, the public link off):
# one sentence in the product's look, in the visitor's language. It is the same bytes for every such address, so it never says
# whether an agent is there, and it names none. No script: its own CSP lets in its inline style only (and runs sandboxed).
PAGE_ABSENT_SENTENCE = {"en": "This chat page is not available.", "fa": "این صفحهٔ گفتگو در دسترس نیست."}
PAGE_ABSENT_HEADERS = (("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
                        "form-action 'none'; sandbox"), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                       ("Referrer-Policy", "no-referrer"))
_PAGE_ABSENT_STYLE = (  # the brand tokens (packages/brand/tokens.css): background, surface, foreground, border; light and dark
    ":root{color-scheme:light dark;--bg:#f4f8fb;--card:#fdfeff;--fg:#0d1a32;--line:rgb(13 26 50/.12);--mark:#007270}"
    "@media (prefers-color-scheme:dark){:root{--bg:#060e20;--card:#0c172b;--fg:#f0f5fa;--line:rgb(255 255 255/.08);--mark:#04ccc8}}"
    "*{box-sizing:border-box}html,body{height:100%;margin:0}"
    "body{display:grid;place-items:center;padding:1.5rem;background:var(--bg);color:var(--fg);"
    "font:400 1rem/1.6 ui-sans-serif,system-ui,-apple-system,'Segoe UI',Roboto,'Noto Sans','Noto Sans Arabic',Tahoma,sans-serif}"
    "main{max-width:28rem;width:100%;padding:2rem 1.75rem;border:1px solid var(--line);border-radius:1rem;background:var(--card);"
    "text-align:center;box-shadow:0 1px 2px rgb(13 26 50/.06)}"
    "main::before{content:'';display:block;width:2.5rem;height:.25rem;margin:0 auto 1.25rem;border-radius:1rem;background:var(--mark)}"
    "h1{margin:0;font-size:1.125rem;font-weight:600}")


def page_absent(request: Request | None = None) -> HTMLResponse:
    """The chat page's 404 (see PAGE_ABSENT_SENTENCE): a page with one sentence, never a hint of the agent."""
    language = "fa" if _persian(request) else "en"
    sentence = PAGE_ABSENT_SENTENCE[language]
    body = (f'<!doctype html><html lang="{language}" dir="{"rtl" if language == "fa" else "ltr"}"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f"<title>{sentence}</title><style>{_PAGE_ABSENT_STYLE}</style></head><body><main><h1>{sentence}</h1></main></body></html>")
    return HTMLResponse(body, status_code=404, headers={"Cache-Control": "no-store", **dict(PAGE_ABSENT_HEADERS)})


def _persian(request: Request | None) -> bool:
    """Whether the visitor's browser puts Persian first among its languages (`Accept-Language`, its first tag)."""
    first = "" if request is None else request.headers.get("accept-language", "").split(",", 1)[0]
    return first.split(";", 1)[0].strip().lower().split("-", 1)[0] == "fa"


def page_unavailable(request: Request | None = None) -> PlainTextResponse:
    """The chat page while its agent cannot answer for a while (starting, restarting, a failure): try again in a moment."""
    return plain(503, PAGE_SENTENCES["unavailable"]["fa" if _persian(request) else "en"], {"Retry-After": str(UNAVAILABLE_RETRY_S)})


def page_stopped(request: Request | None = None) -> PlainTextResponse:
    """The chat page of an agent its owner stopped: not available, contact the business; no retry is suggested."""
    return plain(503, PAGE_SENTENCES["stopped"]["fa" if _persian(request) else "en"])


def stopped(headers: dict[str, str] | None = None) -> JSONResponse:
    """A widget call to an agent its owner stopped (code `agent_stopped`, no Retry-After)."""
    return envelope(503, STOPPED_MESSAGE, kind="server_error", code="agent_stopped", headers=headers)


PAUSED_MESSAGE = "This agent is paused."   # B5 and the owner's decision 7: a fixed sentence, nothing about the owner or the balance


def paused(mcp_body: bytes | None = None, code: str = "agent_paused") -> Response:
    """The answer to a run-starting call while the agent's owner is out of credits. `/v1` gets 402 in the envelope above,
    code `agent_paused`; an MCP `tools/call` of `ask` (`mcp_body`, its message) gets the tool's own `isError` result with that code, as
    the agent's MCP server shapes its refusals (`delivery_mcp._error`), so an MCP client shows the sentence instead of a transport
    failure. An MCP batch (the agent's SDK refuses batches anyway) gets the 402."""
    message = None
    if mcp_body is not None:
        try:
            message = json.loads(mcp_body)
        except (ValueError, RecursionError):
            message = None
    if not isinstance(message, dict):
        return envelope(402, PAUSED_MESSAGE, kind="insufficient_quota", code=code)
    return JSONResponse({"jsonrpc": "2.0", "id": message.get("id"), "result": {
        "content": [{"type": "text", "text": f"{code}: {PAUSED_MESSAGE}"}], "isError": True, "_meta": {"code": code}}},
        headers={"Cache-Control": "no-store", **dict(API_HEADERS)})


class _Relay(StreamingResponse):
    """The upstream's body, passed on as it comes. `release` closes the upstream and gives the key's slot back; it runs when the
    answer ends, when the caller leaves and when anything fails, once."""

    def __init__(self, content: AsyncIterator[bytes], *, status: int, headers: dict[str, str],
                 release: Callable[[], Any]) -> None:
        super().__init__(content, status_code=status, headers=headers)
        self._release = release

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._release()


class AgentGateway:
    """The proxy (the module docstring). One per platform app; its limits and counts are in this process's memory (one process in
    v1, as the Google sign-in's sessions)."""

    def __init__(self, kernel: Any, golive: Any, config: GatewayConfig, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] | None = None, trusted_proxy: bool | None = None, flush_s: float = FLUSH_S) -> None:
        self.kernel, self.golive, self.config = kernel, golive, config
        self.client_id: str = kernel.host.settings.client_id
        self.trusted_proxy = trust_proxy() if trusted_proxy is None else trusted_proxy
        self.flush_s = flush_s
        self._transport = transport
        self._clients: dict[str, httpx.AsyncClient] = {}      # one pool per upstream: an agent that holds its sockets open starves only itself
        self._busy: dict[str, int] = {}                       # calls in flight per agent (workspace), any key, any kind
        self._failures = RateLimiter(window_seconds=WINDOW_S, max_requests=FAILED_AUTH_PER_MINUTE, clock=clock)
        self._requests = RateLimiter(window_seconds=WINDOW_S, max_requests=REQUESTS_PER_MINUTE, clock=clock)
        self._runs = RateLimiter(window_seconds=WINDOW_S, max_requests=RUNS_PER_MINUTE, clock=clock)
        self._inflight: dict[str, int] = {}
        self._counts: dict[tuple[str, date], list[int]] = {}
        self._used: dict[str, datetime] = {}
        self._flusher: asyncio.Task | None = None
        self._flush_lock = asyncio.Lock()
        self._clock = clock
        self._streams: dict[str, int] = {}                   # finding 1: answer streams in flight per visitor address
        self._slugs: dict[str, tuple[float, Any]] = {}       # round 2 (F): slug -> (until, its address or None), at most SLUG_CACHE_S old
        self._receipts: dict[str, tuple[Any, bool]] = {}     # round 2 (D): workspace -> (the served SpecRef, its receipt is a local test)
        # finding 2: an anonymous address's requests to the visitor's door, and its tries of slugs that name nothing, both counted
        # before the database is read (the same values as a key's requests and the failed authentications above)
        self._visits = RateLimiter(window_seconds=WINDOW_S, max_requests=REQUESTS_PER_MINUTE, clock=clock, fail_open=True)
        # round 3: a whole IPv6 /48's widget calls (ten callers' worth), and one address's page and file requests
        self._visits48 = RateLimiter(window_seconds=WINDOW_S, max_requests=VISITS_PER_48, clock=clock, fail_open=True)
        self._pages = RateLimiter(window_seconds=WINDOW_S, max_requests=PAGES_PER_MINUTE, clock=clock, fail_open=True)
        self._page_busy: dict[str, int] = {}                 # round 3: page and file requests in flight per agent (workspace)
        # round 4: the slugs that name nothing of a whole /48, its page requests, its reads of unknown slugs in flight, and one
        # caller's page requests in flight
        self._misses48 = RateLimiter(window_seconds=WINDOW_S, max_requests=MISSES_PER_48, clock=clock)
        self._pages48 = RateLimiter(window_seconds=WINDOW_S, max_requests=PAGES_PER_48, clock=clock, fail_open=True)
        self._lookups: dict[str, int] = {}
        self._reading: dict[str, asyncio.Future] = {}        # round 4: a slug being read now, which its other callers wait for
        self._page_inflight: dict[str, int] = {}
        self._page_freed = asyncio.Event()                   # Set (and replaced) whenever a page slot is given back
        self._misses = RateLimiter(window_seconds=WINDOW_S, max_requests=FAILED_AUTH_PER_MINUTE, clock=clock)
        self._pause: Any = None                               # (B5): the billing object's `owner_pause`, built on first use with billing on
        self._byok: Any = None                                # `byok_runtime.ByokRunGate`, built on first use with billing on

    # -- the upstream client --

    def client(self, upstream: str = "") -> httpx.AsyncClient:
        found = self._clients.get(upstream)
        if found is None:
            # No environment proxy, no redirect, and the timeouts above: a container on this host that stops answers is 503, not a hang.
            # No cookie jar either (finding): the pool is shared by every caller of the agent, so a `Set-Cookie` it kept would be
            # sent with the next caller's request. A policy that allows no domain keeps none.
            found = self._clients[upstream] = httpx.AsyncClient(
                transport=self._transport, trust_env=False, follow_redirects=False,
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
                timeout=httpx.Timeout(connect=CONNECT_S, read=IDLE_S, write=WRITE_S, pool=CONNECT_S),
                limits=httpx.Limits(max_connections=UPSTREAM_CONNECTIONS, max_keepalive_connections=5))
        return found

    # -- the counts --

    def _now(self) -> datetime:
        return self.kernel.clock().astimezone(timezone.utc)

    def _count(self, key_id: str, *, served: int = 0, refused: int = 0) -> None:
        now = self._now()
        entry = self._counts.setdefault((key_id, now.date()), [0, 0])
        entry[0] += served
        entry[1] += refused
        if served:    # "last used" is when the key last had a request served; a refusal does not move it
            self._used[key_id] = now
        if self._flusher is None or self._flusher.done():
            self._flusher = asyncio.get_running_loop().create_task(self._flush_forever())

    async def flush(self) -> None:
        """Write the counts so far (policy's `add_usage`); a failed write puts them back for the next flush."""
        async with self._flush_lock:
            counts, used, self._counts, self._used = self._counts, self._used, {}, {}
            if not counts and not used:
                return
            try:
                async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
                    await add_usage(uow, client_id=self.client_id, counts={key: (v[0], v[1]) for key, v in counts.items()},
                                    used=used)
            except Exception:
                logger.warning("developer key counts were not saved; they are kept for the next flush", exc_info=True)
                for key, (served, refused) in counts.items():
                    entry = self._counts.setdefault(key, [0, 0])
                    entry[0] += served
                    entry[1] += refused
                for key_id, when in used.items():
                    self._used[key_id] = max(when, self._used.get(key_id, when))

    async def _flush_forever(self) -> None:
        while True:
            await asyncio.sleep(self.flush_s)
            await self.flush()

    async def close(self) -> None:
        """At the host's exit (`serve`): stop the flusher, write the last counts, close the upstream client."""
        flusher, self._flusher = self._flusher, None
        if flusher is not None:
            flusher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await flusher
        await self.flush()
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            await client.aclose()

    # -- the answers --

    def _limited(self, limiter: RateLimiter | None, key: str, *, code: str = "rate_limit_exceeded", retry: int | None = None,
                 message: str = "Rate limit exceeded: slow down", limit: int | None = None) -> JSONResponse:
        """429 with `Retry-After` and `X-RateLimit-Limit/-Remaining/-Reset` of the limit that refused (`limiter`, or `limit` for the
        in-flight count, which has no window)."""
        wait = limiter.retry_after(key) if retry is None and limiter is not None else (retry or 1)
        shown = limit if limit is not None else limiter.limit
        return envelope(429, message, kind="rate_limit_error", code=code, headers={
            "Retry-After": str(wait), "X-RateLimit-Limit": str(shown), "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(wait)})

    def _refuse_auth(self, address: str, mcp: bool = False, token: bool = True) -> JSONResponse:
        """THE 401, counted against the address; the failure past the limit is the 429."""
        if not self._failures.allow(address):
            logger.warning("agent gateway refused (too many failed authentications)")   # a fixed line: no path, no key
            return self._limited(self._failures, address)
        return unauthorized(mcp, token)

    # -- the pause (B5) --

    async def _paused(self, workspace_id: str) -> str | None:
        """Why the agent is paused, or `None`: `agent_paused` (the owner is out of credits) or `plan_required` (the owner's plan has no
        live agents; the billing object's `owner_pause`, at most 30 s old). Billing off: never."""
        billing = getattr(self.kernel, "_billing", None)
        if billing is None:
            return None
        if self._pause is None or self._pause.billing is not billing:   # the billing object's own pause check (hosts/billing_port.py)
            from agentogami.hosts.workspace_owner import owner_lookup
            self._pause = billing.owner_pause(owner_lookup(self.golive, self.client_id), clock=self._clock)
        return await self._pause.reason(workspace_id)

    async def _byok_refused(self, workspace_id: str, request_key: str | None) -> str | None:
        """The hosted-run allowance of an agent on its owner's own provider key (`byok_runtime.ByokRunGate`): None to pass, or the
        refusal code (`byok_run_limit_reached`, `byok_not_in_plan`). Asked last, once the call holds its slots, so a call refused for
        another reason is never counted or charged as a run. Billing off: never."""
        billing = getattr(self.kernel, "_billing", None)
        if billing is None:
            return None
        if self._byok is None or self._byok.billing is not billing:
            from agentogami.hosts.byok_runtime import ByokRunGate, workspace_model_choices
            self._byok = ByokRunGate(billing, workspace_model_choices(getattr(self.golive, "products", None), self.client_id,
                                                                      self.kernel.host.units))
        return await self._byok.admit(workspace_id, request_key)

    def _give_back(self, workspace_id: str, key_id: str = "", counted: bool = False) -> None:
        """The slots a call took, given back when it is refused after taking them (as `_forward`'s release does)."""
        left = self._busy.get(workspace_id, 1) - 1
        if left > 0:
            self._busy[workspace_id] = left
        else:
            self._busy.pop(workspace_id, None)
        if counted:
            left = self._inflight.get(key_id, 1) - 1
            if left > 0:
                self._inflight[key_id] = left
            else:
                self._inflight.pop(key_id, None)

    # -- one request --

    async def handle(self, request: Request, slug: str, kind: str, run_id: str | None = None) -> Response:
        address = client_address(request, trusted_proxy=self.trusted_proxy)
        if not _SLUG.fullmatch(slug) or (kind == "run" and (run_id is None or not _RUN.fullmatch(run_id)
                                                           or KEY_PREFIX in run_id.lower())):
            return not_found()   # a path that names nothing (the shape alone says so; a key in a path is never one): nothing is read or forwarded
        mcp = kind == "mcp"
        if mcp and not origin_allowed(request.headers.get("origin"), request.headers.get("host"), public_url=self.config.public_url):
            logger.warning("agent gateway refused (an Origin of another host)")   # a page of another site never calls MCP (a fixed line: no origin)
            return envelope(403, "Cross-origin requests are not accepted.", kind="permission_error", code="forbidden_origin")
        token = _bearer(request)
        if token is None or not checksum_ok(token) or _key_in_query(request):
            logger.warning("agent gateway refused (no usable key): %s", request.url.path)
            return self._refuse_auth(address, mcp, token=token is not None)
        try:
            async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
                found = await find_key(uow, self.client_id, key_digest(token))
        except StateUnavailable:
            return envelope(503, "The service is not available right now.", kind="server_error", code="agent_unavailable",
                            headers={"Retry-After": str(UNAVAILABLE_RETRY_S)})
        if found is None or found.revoked or found.slug != slug:
            logger.warning("agent gateway refused (key not valid for this agent): %s", request.url.path)
            return self._refuse_auth(address, mcp)
        state = await asyncio.to_thread(self.golive.state_of, found.workspace_id)
        if state is not None and state.audience == "internal":
            return envelope(403, "This agent is internal: it takes no developer keys", kind="permission_error",
                            code="internal_agent")
        if (state is None or state.kind != "serve" or state.serving is None or state.upstream is None
                or not UPSTREAM.fullmatch(state.upstream)
                or state.gateway_sha256 != self.config.gateway_sha256(found.workspace_id)):
            return unavailable()    # (the last test: the agent runs with another gateway secret than ours, after a rotation: it would refuse us)
        if mcp and not state.mcp:
            return not_found()      # served before phase 2 (or by a deployer without it): no MCP here until a Stop and a Start
        key_id, workspace_id = found.key_id, found.workspace_id
        asks = holds = False
        if mcp:
            calls = mcp_calls(await request.body())
            if calls is None:     # nested too deeply to read: a bad request, not our fault and not the agent's to choke on
                return envelope(400, "The request body cannot be read", kind="invalid_request_error", code="invalid_json")
            asks, holds = calls
        if (kind == "chat" or asks) and (why := await self._paused(workspace_id)) is not None:
            return paused(await request.body() if mcp else None, why)
        # (no await below: the checks and the slots are one breath, so a burst cannot all pass)
        if self._busy.get(workspace_id, 0) >= UPSTREAM_CONCURRENT:     # first: it is the agent's, not the key's, and costs the key nothing
            logger.warning("agent gateway: the agent of workspace %s has %s calls in flight", workspace_id, UPSTREAM_CONCURRENT)
            return envelope(429, "This agent is busy: try again in a moment", kind="rate_limit_error", code="agent_busy",
                            headers={"Retry-After": str(CONCURRENCY_RETRY_S)})
        if not self._requests.allow(key_id):
            self._count(key_id, refused=1)
            return self._limited(self._requests, key_id)
        starts = kind == "chat" or asks        # the calls that cost a run: a chat call, an MCP `ask`
        counted = starts or holds              # the calls that hold a connection open for long: those and `get_run` with a wait
        if counted and self._inflight.get(key_id, 0) >= CONCURRENT_RUNS:     # first: a call refused for the four-at-once rule burns no run of the minute
            self._count(key_id, refused=1)
            return self._limited(None, key_id, code="too_many_concurrent_runs", retry=CONCURRENCY_RETRY_S, limit=CONCURRENT_RUNS,
                                 message=f"At most {CONCURRENT_RUNS} runs at once: wait for one to finish")
        if starts and not self._runs.allow(key_id):
            self._count(key_id, refused=1)
            return self._limited(self._runs, key_id)
        self._count(key_id, served=1)
        self._busy[workspace_id] = self._busy.get(workspace_id, 0) + 1
        if counted:
            self._inflight[key_id] = self._inflight.get(key_id, 0) + 1
        if starts:
            idempotency = request.headers.get("idempotency-key")
            request_key = None if not idempotency else hashlib.sha256(f"{key_id}\x00{idempotency}".encode()).hexdigest()[:32]
            why = await self._byok_refused(workspace_id, request_key)
            if why is not None:
                self._give_back(workspace_id, key_id, counted)
                return paused(await request.body() if mcp else None, why)
        method, path = _FORWARDED.get(kind, ("GET", f"/api/runs/{run_id}"))
        passed = PASSED_REQUEST_HEADERS + (MCP_REQUEST_HEADERS if kind == "mcp" else ())
        headers = {name: value for name in passed if (value := request.headers.get(name)) is not None}
        headers.update({GATEWAY_HEADER: self.config.gateway_secret(workspace_id), KEY_HEADER: key_id})
        return await self._forward(request, workspace_id, state.upstream, method, path, headers, door="api", key_id=key_id,
                                   counted=counted)

    # -- the visitor's door --

    async def visit(self, request: Request, slug: str, door: str, path: str) -> Response:
        """One anonymous visitor's request to a live customer agent's own chat page (`door` "page"), its widget script ("script") or
        its widget calls ("visitor"), forwarded to `path` on the agent (the module docstring's second table). The route chose `path`;
        nothing of the visitor's address but the slug is read."""
        page = door != "visitor"
        # the chat page itself is a real page (`page_absent`); its files and the widget's calls keep their plain 404s
        missing = (lambda: page_absent(request)) if path == "/chat" else page_not_found if page else not_found
        down = (lambda: page_unavailable(request)) if page else unavailable
        if not _SLUG.fullmatch(slug):
            return missing()
        if not self.trusted_proxy:
            # round 2 (A): without the platform's proxy every visitor is that proxy's one address, so one stranger's tries would close
            # the door for everyone: it stays closed instead (mount_gateway warns), and nothing is read
            return page_unavailable(request) if page else unavailable()
        visitor = client_address(request, trusted_proxy=self.trusted_proxy)
        bucket, site = _bucket(request, visitor), _bucket(request, visitor, wide=True)
        # finding 2: the address's limits come before the database is read. Ten slugs a minute that name nothing (as ten failed
        # keys), then nothing more from that caller until the window passes. Per caller (an IPv6 /64, round 3: a carrier gives each device its own /64 of a shared /48): 120 widget calls a
        # minute, under a /48 ceiling of ten callers' worth; and 600 page and file requests (round 3, 1: an office or a carrier NAT
        # loads the page many times, so they have their own, larger limit; their slug is read at most every 30 s).
        # Round 4: the misses count per caller (a /64), so one phone's typos never lock out its carrier's /48; the /48 as a whole has
        # a ceiling of ten callers' worth, as do its widget calls and page requests.
        for limiter, key in ((self._misses, bucket), (self._misses48, site)):
            if limiter.blocked(key):
                logger.warning("agent gateway refused a visitor (too many addresses that name nothing)")
                return self._visitor_limited(page, limiter, key)
        if page:
            if not self._pages.allow(bucket):
                return self._visitor_limited(page, self._pages, bucket)
            if site != bucket and not self._pages48.allow(site):
                return self._visitor_limited(page, self._pages48, site)
        elif not self._visits.allow(bucket):
            return self._visitor_limited(page, self._visits, bucket)
        elif site != bucket and not self._visits48.allow(site):
            return self._visitor_limited(page, self._visits48, site)
        address = self._remembered(slug)
        if address is _UNREAD:
            # Round 4, 2: a slug not yet known costs a read, and its miss is counted only after it: so at most LOOKUPS_PER_48 reads
            # of DIFFERENT slugs per /48 at once (no await between the check and the count), and a parallel burst of made-up slugs
            # cannot run ahead of the count. Callers of a slug already being read wait for that one read (a page's files at once).
            pending, owner = self._reading.get(slug), False
            if pending is None:
                if self._lookups.get(site, 0) >= LOOKUPS_PER_48:
                    return self._visitor_limited(page, self._misses48, site, retry=CONCURRENCY_RETRY_S)
                self._lookups[site] = self._lookups.get(site, 0) + 1
                pending = self._reading[slug] = asyncio.ensure_future(self._address(slug))
                owner = True
            try:
                address = await asyncio.shield(pending)
            except StateUnavailable:
                return down()
            finally:
                if owner:
                    self._reading.pop(slug, None)
                    left = self._lookups.get(site, 1) - 1
                    if left > 0:
                        self._lookups[site] = left
                    else:
                        self._lookups.pop(site, None)
        if address is None or address.retired_at is not None or not address.public_chat:
            self._misses.allow(bucket)
            if site != bucket:
                self._misses48.allow(site)
            # an unknown slug and a deleted workspace's: nothing is there. nor while the client has not turned the public link
            # on (an address made before was kept on): the platform does not say the agent exists
            return missing()
        workspace_id = address.workspace_id
        state = await asyncio.to_thread(self.golive.state_of, workspace_id)
        # finding 8, the live view's own conditions (golive._public_chat) as far as the deployer's state tells them: a customer
        # agent with a widget (an internal one has none, and the platform does not say it exists), not a stand-in model (its
        # read-back receipt names a local provider), served on the ingress with the platform's current gateway secret, and accepting
        # a session from the platform's own page (served before a Stop and a Start). The person's own "put it live" record is
        # the app's (live_fact): the deployer serves only what the app asked for on such a record, so it is not read again here.
        if state is not None and (state.audience == "internal" or (state.kind == "serve" and state.public_key is None)):
            self._misses.allow(bucket)
            if site != bucket:
                self._misses48.allow(site)
            return missing()
        if state is not None and state.kind == "stop" and state.status != "failed":
            return page_stopped(request) if page else stopped(_cors(request, state))   # its owner stopped it (or is stopping it)
        if (state is None or state.kind != "serve" or state.serving is None or state.upstream is None
                or not UPSTREAM.fullmatch(state.upstream) or state.gateway_sha256 != self.config.gateway_sha256(workspace_id)
                or self.config.public_url not in state.allowed_origins):
            return page_unavailable(request) if page else unavailable(None if state is None else _cors(request, state))
        proof = self._proof(workspace_id, state)
        if proof == "stand_in":
            self._misses.allow(bucket)
            if site != bucket:
                self._misses48.allow(site)
            return missing()
        if proof == "unknown":
            return page_unavailable(request) if page else unavailable(_cors(request, state))
        cors = {} if page else _cors(request, state)
        if door == "visitor" and path == "/widget/v1/messages" and request.method == "POST":
            why = await self._paused(workspace_id)       # A message is the one visitor call that starts a run
            if why is not None:
                return envelope(402, PAUSED_MESSAGE, kind="insufficient_quota", code=why, headers=cors)
        if page and not await self._page_turn(workspace_id, bucket):
            # round 3, 1 and round 4, 3: the page's files never take more than PAGE_CONCURRENT of the visitors' share (the widget
            # keeps the rest), nor one caller more than PAGES_IN_FLIGHT of those; a file waits its turn first
            return plain(429, "This agent is busy: try again in a moment.", {"Retry-After": str(CONCURRENCY_RETRY_S)})
        # (no await below: the checks and the slots are one breath, so a burst cannot all pass)
        # finding 1: the visitors of an agent hold at most VISITOR_CONCURRENT of its UPSTREAM_CONCURRENT slots, so its developer
        # keys always keep the rest; and one address holds at most VISITOR_STREAMS answer streams (the events route is long and the
        # agent limits no read of it).
        if self._busy.get(workspace_id, 0) >= min(VISITOR_CONCURRENT, UPSTREAM_CONCURRENT):
            logger.warning("agent gateway: the visitors of workspace %s hold their share of its calls", workspace_id)
            if page:
                return plain(429, "This agent is busy: try again in a moment.", {"Retry-After": str(CONCURRENCY_RETRY_S)})
            return envelope(429, "This agent is busy: try again in a moment", kind="rate_limit_error", code="agent_busy",
                            headers={"Retry-After": str(CONCURRENCY_RETRY_S), **cors})
        stream = door == "visitor" and request.method == "GET" and path.endswith("/events")
        if stream and self._streams.get(bucket, 0) >= VISITOR_STREAMS:
            return envelope(429, f"At most {VISITOR_STREAMS} answers at once: wait for one to finish", kind="rate_limit_error",
                            code="too_many_streams", headers={"Retry-After": str(CONCURRENCY_RETRY_S), **cors})
        self._busy[workspace_id] = self._busy.get(workspace_id, 0) + 1
        if page:
            self._page_busy[workspace_id] = self._page_busy.get(workspace_id, 0) + 1
            self._page_inflight[bucket] = self._page_inflight.get(bucket, 0) + 1
        if stream:
            self._streams[bucket] = self._streams.get(bucket, 0) + 1
        if door == "visitor" and path == "/widget/v1/messages" and request.method == "POST":
            why = await self._byok_refused(workspace_id, None)   # each message is a run of its own
            if why is not None:
                self._give_back(workspace_id)
                return envelope(402, PAUSED_MESSAGE, kind="insufficient_quota", code=why, headers=cors)
        if page:
            headers = {name: value for name in FILE_REQUEST_HEADERS if (value := request.headers.get(name)) is not None}
        else:
            headers = {name: value for name in VISITOR_REQUEST_HEADERS if (value := request.headers.get(name)) is not None}
            token = request.headers.get("authorization", "")
            if token.startswith(VISITOR_TOKEN):
                headers["Authorization"] = token
            headers[GATEWAY_HEADER] = self.config.gateway_secret(workspace_id)
            if _an_address(visitor):     # finding 6: only an address the agent can count under; else it counts the proxy's
                headers[VISITOR_HEADER] = visitor
        return await self._forward(request, workspace_id, state.upstream, request.method, path, headers, door=door,
                                   stream_key=bucket if stream else None, page_key=bucket if page else None)

    async def _page_turn(self, workspace_id: str, bucket: str) -> bool:
        """True once the agent has a free page slot (`PAGE_CONCURRENT`) and the caller one of its own
        (`PAGES_IN_FLIGHT`), False when none came within `PAGE_WAIT_S`. A browser asks for all of the page's files at once (over
        HTTP/2), more than one caller's slots, so a file that finds them taken waits for one to be given back instead of a 429 that
        leaves the page blank; a waiting file holds no slot and reaches no agent. The caller returns with no await after True, so
        the slot it then takes is still free."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PAGE_WAIT_S
        while self._page_busy.get(workspace_id, 0) >= PAGE_CONCURRENT or self._page_inflight.get(bucket, 0) >= PAGES_IN_FLIGHT:
            left = deadline - loop.time()
            if left <= 0:
                return False
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._page_freed.wait(), left)
        return True

    def forget(self, slug: str) -> None:
        """The client switched the public link: the next request reads the address again (not up to SLUG_CACHE_S later)."""
        self._slugs.pop(slug, None)

    # -- the team door --

    async def team(self, request: Request, principal: Any, workspace_id: str, path: str,
                   recheck: Callable[[], bool] | None = None) -> Response:
        """One signed-in person's call to a live team agent's team chat (`/api/workspaces/<id>/team-chat/widget/v1/...`), forwarded
        to `path` on the agent (the same `/widget/v1` calls the visitor's door forwards). The checks, in order:

        1. the person is of the agent's account (`ProductServices.account_member`: the same client and tenant as the workspace's
           owner, a person, not a service) AND is its owner or a person the live Google registry knows (`_team_person`); anything
           else is the 404 of an unknown workspace. Signed out never gets here (401);
        2. the agent is a team (internal) agent the deployer serves; a customer agent, or none, is 404 (its people use the public door);
        3. it is served on the ingress with the platform's current gateway secret, a widget key and the platform's own page among its
           sites ('s Go live), else 503 (`team_chat: restart_needed`; a Start gives it one);
        4. a message (the one call that starts a run) while the owner is paused: 402;
        5. the agent's visitors' share of its calls (`VISITOR_CONCURRENT`), the person's requests a minute (`REQUESTS_PER_MINUTE`, under
           `team:<member>`) and their answer streams (`VISITOR_STREAMS`): 429.

        What reaches the agent: `Content-Type`, `Accept`, `User-Agent`, `Last-Event-ID`; the platform's own page as `Origin` (whatever
        the browser sent); the visitor token from `X-Agentogami-Visitor-Token` as `Authorization` (only a `Bearer wst1.` one); the
        agent's own gateway secret; and the member's opaque name (`delivery_widget.member_subject`, `X-Agentogami-Member`), which the
        agent checks against the token. Never the person's Studio token, a cookie, a forwarding header or an inbound `X-Agentogami-*`.
        The answer passes as the visitor door's does (JSON or an event stream only).

        A team builder signs in with the account owner's principal, but is another person to a team agent: their member name is made
        from their own id (`invite_account(email)`, the session's person, `request.state.team_person`), so the agent's memory, profile,
        conversations and rate bucket are theirs, not the owner's. `recheck` (the person still signed in) ends an answer stream at
        the first chunk after `STREAM_RECHECK_S` once it says no."""
        from agentogami.hosts.delivery_widget import MEMBER_HEADER, member_subject
        products = getattr(self.golive, "products", None)
        if products is None:
            return not_found()
        store = await asyncio.to_thread(products.account_member, principal, workspace_id)    # 404 for anyone else
        if not await self._team_person(principal, store, workspace_id):
            logger.warning("team chat refused: not the owner or a signed-in person of the account")
            return not_found()
        state = await asyncio.to_thread(self.golive.state_of, workspace_id)
        if state is None or state.audience != "internal" or state.kind != "serve" or state.serving is None:
            return not_found()
        if (state.upstream is None or not UPSTREAM.fullmatch(state.upstream) or state.public_key is None
                or state.gateway_sha256 != self.config.gateway_sha256(workspace_id) or self.config.public_url not in state.allowed_origins):
            return unavailable()
        if path == "/widget/v1/messages" and request.method == "POST":
            why = await self._paused(workspace_id)
            if why is not None:
                return envelope(402, PAUSED_MESSAGE, kind="insufficient_quota", code=why)
        person = getattr(getattr(request, "state", None), "team_person", None)
        subject = principal.subject_id
        if getattr(person, "role", None) == "builder":   # the owner's principal, another person: their own member name
            from agentogami.hosts.identity_registry import invite_account
            subject = invite_account(person.email)
        member = member_subject(principal.client_id, principal.tenant_id, subject)
        key = f"team:{member}"
        # (no await below: the checks and the slots are one breath, so a burst cannot all pass)
        if self._busy.get(workspace_id, 0) >= min(VISITOR_CONCURRENT, UPSTREAM_CONCURRENT):
            return envelope(429, "This agent is busy: try again in a moment", kind="rate_limit_error", code="agent_busy",
                            headers={"Retry-After": str(CONCURRENCY_RETRY_S)})
        if not self._visits.allow(key):
            return self._visitor_limited(False, self._visits, key)
        stream = request.method == "GET" and path.endswith("/events")
        if stream and self._streams.get(key, 0) >= VISITOR_STREAMS:
            return envelope(429, f"At most {VISITOR_STREAMS} answers at once: wait for one to finish", kind="rate_limit_error",
                            code="too_many_streams", headers={"Retry-After": str(CONCURRENCY_RETRY_S)})
        self._busy[workspace_id] = self._busy.get(workspace_id, 0) + 1
        if stream:
            self._streams[key] = self._streams.get(key, 0) + 1
        headers = {name: value for name in TEAM_REQUEST_HEADERS if (value := request.headers.get(name)) is not None}
        token = request.headers.get(TEAM_TOKEN_HEADER, "")
        if token.startswith(VISITOR_TOKEN):
            headers["Authorization"] = token
        headers.update({"Origin": self.config.public_url, GATEWAY_HEADER: self.config.gateway_secret(workspace_id),
                        MEMBER_HEADER: member})
        return await self._forward(request, workspace_id, state.upstream, request.method, path, headers, door="visitor",
                                   stream_key=key if stream else None, recheck=recheck if stream else None)

    async def _team_person(self, principal: Any, store: Any, workspace_id: str) -> bool:
        """review 7: a person of the account is the workspace's owner, or a person the live Google registry knows as exactly
        this principal (`IdentityRegistry.current`). A token of the deploy file's table is kind `user` by default and may share the
        owner's account, so the account alone is not enough. Today an account is one person (an invite makes its own), so in
        practice this is the owner; it fails closed for anyone else."""
        from agentogami.hosts.product import principal_binding
        try:
            owner = (await asyncio.to_thread(store.status, workspace_id)).get("principal")
        except (KeyError, OSError, ValueError, TypeError):
            return False
        if owner == principal_binding(principal):
            return True
        registry = getattr(getattr(self.golive, "authority", None), "registry", None)
        if registry is None:
            return False
        found = registry.current(principal.client_id, principal.tenant_id, principal.subject_id)
        return found is not None and found.principal == principal

    def _remembered(self, slug: str) -> Any:
        """The slug's remembered address (or None for a slug known to name nothing), or `_UNREAD` when it must be read."""
        found = self._slugs.get(slug)
        return found[1] if found is not None and found[0] > (self._clock or time.time)() else _UNREAD

    async def _address(self, slug: str) -> Any:
        """The slug's address (or None), read at most every SLUG_CACHE_S per slug (round 2, F), so a page and its files cost one read."""
        now = (self._clock or time.time)()
        found = self._slugs.get(slug)
        if found is not None and found[0] > now:
            return found[1]
        async with self.kernel.host.units(Scope.system(self.client_id)) as uow:
            address = await address_by_slug(uow, self.client_id, slug)
        if len(self._slugs) >= SLUG_CACHE_MAX:
            self._slugs = {key: value for key, value in self._slugs.items() if value[0] > now}
        if len(self._slugs) < SLUG_CACHE_MAX:
            self._slugs[slug] = (now + SLUG_CACHE_S, address)
        return address

    def _proof(self, workspace_id: str, state: Any) -> str:
        """Round 2 (D), live_fact's rule as far as the deployer's state proves it: "real" when the version served now was read back
        with a receipt of a real provider, "stand_in" when its receipt is a local test (an empty or missing provider counts as one, as
        `delivery_receipt.check_receipt` counts it), "unknown" when nothing proves either. A state answering the served version itself
        (status live) carries its receipt, and the gateway remembers it; while a newer version starts or after it failed, the state
        carries none and says the served version's provider instead (`serving_provider`). A state of an earlier deployer says neither:
        the remembered receipt of the SAME served version decides, and with nothing remembered (the platform restarted meanwhile) it is
        unknown and the page is unavailable until the next live state (the person's own recorded receipt is in their workspace, which
        the gateway does not read for an anonymous visitor)."""
        from agentogami.hosts.delivery_receipt import LOCAL_PROVIDERS   # (it loads Studio's records: only where the platform asks)
        if state.status == "live" and state.spec_ref == state.serving and state.receipt is not None:
            provider = state.receipt.get("provider") if isinstance(state.receipt, dict) else None
            local = not isinstance(provider, str) or provider == "" or provider in LOCAL_PROVIDERS
            self._receipts[workspace_id] = (state.serving, local)
        elif state.serving is not None and state.serving_provider is not None:      # said by the deployer, also after a restart of the platform
            self._receipts[workspace_id] = (state.serving, state.serving_provider == "" or state.serving_provider in LOCAL_PROVIDERS)
        known = self._receipts.get(workspace_id)
        if known is None or known[0] != state.serving:
            return "unknown"
        return "stand_in" if known[1] else "real"

    def _visitor_limited(self, page: bool, limiter: RateLimiter, visitor: str, retry: int | None = None) -> Response:
        wait = retry if retry is not None else limiter.retry_after(visitor)
        if page:
            return plain(429, "Too many requests: try again in a moment.", {"Retry-After": str(wait)})
        return envelope(429, "Rate limit exceeded: slow down", kind="rate_limit_error", code="rate_limit_exceeded",
                        headers={"Retry-After": str(wait)})

    async def _forward(self, request: Request, workspace_id: str, upstream: str, method: str, path: str, headers: dict[str, str], *,
                       door: str, key_id: str = "", counted: bool = False, stream_key: str | None = None,
                       page_key: str | None = None, recheck: Callable[[], bool] | None = None) -> Response:
        """Send one call to the agent and pass its answer on as it comes. `door` is "api" (a developer key's), "visitor" (a widget
        call), "page" or "script" (the chat page's files, the widget script): it decides the refusals' shape and the headers passed."""
        upstream_response: httpx.Response | None = None
        released = False
        page = door in ("page", "script")

        async def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            left = self._busy.get(workspace_id, 1) - 1
            if left > 0:
                self._busy[workspace_id] = left
            else:
                self._busy.pop(workspace_id, None)
            if counted:
                left = self._inflight.get(key_id, 1) - 1
                if left > 0:
                    self._inflight[key_id] = left
                else:
                    self._inflight.pop(key_id, None)
            if page_key is not None:
                left = self._page_busy.get(workspace_id, 1) - 1
                if left > 0:
                    self._page_busy[workspace_id] = left
                else:
                    self._page_busy.pop(workspace_id, None)
                left = self._page_inflight.get(page_key, 1) - 1
                if left > 0:
                    self._page_inflight[page_key] = left
                else:
                    self._page_inflight.pop(page_key, None)
                freed, self._page_freed = self._page_freed, asyncio.Event()
                freed.set()          # Every file waiting for a page slot looks again
            if stream_key is not None:
                left = self._streams.get(stream_key, 1) - 1
                if left > 0:
                    self._streams[stream_key] = left
                else:
                    self._streams.pop(stream_key, None)
            if upstream_response is not None:
                await upstream_response.aclose()

        try:
            headers = {**headers, "Accept-Encoding": "identity"}
            body = await request.body() if method == "POST" else None   # (read once: the request caches it)
            built = self.client(upstream).build_request(method, upstream + path, headers=headers, content=body)
            upstream_response = await self.client(upstream).send(built, stream=True)
        except BaseException as failure:
            if not isinstance(failure, (httpx.HTTPError, ValueError)):
                await release()      # cancelled, or something unforeseen (the body cap's 413): the slot goes back, the error goes on
                raise
            await release()
            if isinstance(failure, httpx.ReadTimeout):
                if page:
                    return plain(504, "The agent did not answer in time.")
                return envelope(504, "The agent did not answer in time", kind="server_error", code="timeout")
            logger.warning("agent gateway: the agent of workspace %s did not answer", workspace_id)
            return page_unavailable(request) if page else unavailable()
        status = upstream_response.status_code
        # The agent's 401 to a VISITOR is about the visitor's token (the page starts a new session); anywhere else it, a 407 and a
        # redirect are the agent's misconfiguration, never the caller's to read.
        if (status == 401 and door != "visitor") or status == 407 or 300 <= status < 400 and status != 304:
            await release()
            logger.warning("agent gateway: the agent of workspace %s refused the gateway (%s)", workspace_id, status)
            return page_unavailable(request) if page else unavailable()
        media = upstream_response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if door == "visitor" and status != 204 and media not in VISITOR_TYPES:
            # finding 3: an answer on the platform's own origin that a browser could render or run (HTML, a script, an SVG ...)
            # is never passed on, whatever the agent says: a buggy or compromised agent cannot reach the platform's pages through it
            await release()
            logger.warning("agent gateway: the agent of workspace %s answered a visitor with %r", workspace_id, media[:60])
            return unavailable()
        if page and status not in (200, 304):
            await release()     # the agent's own error page is not passed on: the platform's plain answer instead
            return (page_absent(request) if path == "/chat" else page_not_found()) if status == 404 else page_unavailable(request)
        if door == "api":
            out = {name: value for name in PASSED_RESPONSE_HEADERS if (value := upstream_response.headers.get(name)) is not None}
            out.update({"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
                        "X-RateLimit-Limit": str(self._requests.limit), "X-RateLimit-Remaining": str(self._requests.remaining(key_id)),
                        "X-RateLimit-Reset": str(self._requests.retry_after(key_id))})
            out.update(API_HEADERS)
        elif door == "visitor":
            out = {name: value for name in VISITOR_RESPONSE_HEADERS if (value := upstream_response.headers.get(name)) is not None}
            out.update({"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
            out.update(API_HEADERS)
        else:
            out = {name: value for name in FILE_RESPONSE_HEADERS if (value := upstream_response.headers.get(name)) is not None}
            # the type is the file's, from its name: the chat page is HTML, its files script, style or font (never the agent's word)
            out["Content-Type"] = PAGE_TYPE if path == "/chat" else FILE_TYPES[path[path.rfind("."):]]
            out.update(WIDGET_SCRIPT_HEADERS if door == "script" else PAGE_ANSWER_HEADERS)
        if status in (204, 304):
            await release()     # no body to pass on (a preflight's 204, a file the browser already has)
            return Response(status_code=status, headers=out)
        response = upstream_response

        async def relay() -> AsyncIterator[bytes]:
            from agentogami.hosts.auth import STREAM_RECHECK_S
            loop = asyncio.get_running_loop()
            recheck_at = loop.time() + STREAM_RECHECK_S
            try:
                async for chunk in response.aiter_bytes():
                    if recheck is not None and loop.time() >= recheck_at:
                        if not recheck():
                            logger.info("team chat: an answer stream ended: the person is no longer signed in for it")
                            return
                        recheck_at = loop.time() + STREAM_RECHECK_S
                    yield chunk
            except httpx.HTTPError:
                logger.warning("agent gateway: the answer of workspace %s stopped early", workspace_id)

        return _Relay(relay(), status=status, headers=out, release=release)


# Pattern from hermes-agent@0a374d16 gateway/platforms/api_server.py:_check_auth (L1586: the `Bearer ` prefix, the token stripped),
# with changes: the key is looked up by its sha256 in the platform database, not compared with one configured key.
def _bearer(request: Request) -> str | None:
    """The token of `Authorization: Bearer <token>`, or `None` for any other shape."""
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        return None
    token = header[7:].strip()
    return token or None


def _key_in_query(request: Request) -> bool:
    """A key in the address ends up in logs and histories: it is refused wherever it is, even beside a good header."""
    return any(KEY_PREFIX in key.lower() or KEY_PREFIX in value.lower() for key, value in request.query_params.multi_items())


def _an_address(value: str) -> bool:
    """finding 6: whether `client_address` gave an IP address or an IPv6 /64 (not "unknown" or a header's junk)."""
    if not value or len(value) > MAX_VISITOR_ADDRESS:
        return False
    try:
        ipaddress.ip_network(value, strict=False)
    except ValueError:
        return False
    return True


_UNREAD = object()   # `_remembered`: the slug must be read


def _bucket(request: Request, visitor: str, *, wide: bool = False) -> str:
    """Round 2 (B, C) and round 3 (2): what a visitor's limits count under. A real address, an IPv6 one as its /64 (one device: a
    carrier gives each its own /64 of a shared /48), or with `wide` as its /48 (one site's whole allocation: the slugs-that-name-nothing
    count and the /48 ceiling, so a stranger with many /64s is still one prober); anything else a forwarded header said is the
    connection's own peer, never a fresh bucket of its own choosing."""
    if not _an_address(visitor):
        return "peer:" + (request.client.host if request.client else "")
    network = ipaddress.ip_network(visitor, strict=False)
    if network.version == 6 and network.prefixlen > (48 if wide else 64):
        network = network.supernet(new_prefix=48 if wide else 64)
    return str(network.network_address) if network.prefixlen == network.max_prefixlen else str(network)


def _cors(request: Request, state: Any) -> dict[str, str]:
    """finding 7: the gateway's own refusal of a widget call, readable by a site the agent's widget allows (its `Origin` among
    the state's allowed origins), so the widget can say "paused" or "busy". Any other site reads nothing."""
    origin = request.headers.get("origin")
    try:
        normal = normalize_origin(origin) if origin else None
    except ValueError:
        normal = None
    if normal is None or normal not in state.allowed_origins:
        return {}
    return {"Access-Control-Allow-Origin": normal, "Vary": "Origin"}


def agent_gateway_router(gateway: AgentGateway) -> APIRouter:
    router = APIRouter(tags=["developer-gateway"])

    @router.get("/agents/{slug}/v1/models")
    async def models(request: Request, slug: str) -> Response:
        return await gateway.handle(request, slug, "models")

    @router.post("/agents/{slug}/v1/chat/completions")
    async def chat(request: Request, slug: str) -> Response:
        return await gateway.handle(request, slug, "chat")

    # (the agent, not this proxy, replaces a refused run's text with the fixed sentence: hosts/api.py, GET /api/runs/<id>)
    @router.get("/agents/{slug}/v1/runs/{run_id}")
    async def run(request: Request, slug: str, run_id: str) -> Response:
        return await gateway.handle(request, slug, "run", run_id)

    @router.post("/agents/{slug}/mcp")
    async def mcp(request: Request, slug: str) -> Response:
        return await gateway.handle(request, slug, "mcp")

    # -- the visitor's door (the module docstring's second table); every other path and method falls to the 404s below --

    @router.get("/agents/{slug}/chat")
    async def chat_page(request: Request, slug: str) -> Response:
        return await gateway.visit(request, slug, "page", "/chat")

    @router.get("/agents/{slug}/theme-init.js")
    async def theme_script(request: Request, slug: str) -> Response:
        return await gateway.visit(request, slug, "page", "/theme-init.js")

    @router.get("/agents/{slug}/assets/{name}")
    async def page_file(request: Request, slug: str, name: str) -> Response:
        if not _ASSET.fullmatch(name):
            return page_not_found()     # (`..`, a dot-file, a source map, a page: nothing but the built page's own files)
        return await gateway.visit(request, slug, "page", f"/assets/{name}")

    @router.get("/agents/{slug}/widget.js")
    async def widget_script(request: Request, slug: str) -> Response:
        return await gateway.visit(request, slug, "script", "/widget.js")

    @router.api_route("/agents/{slug}/widget/v1/config", methods=["GET", "OPTIONS"])
    async def widget_config(request: Request, slug: str) -> Response:
        return await gateway.visit(request, slug, "visitor", "/widget/v1/config")

    @router.api_route("/agents/{slug}/widget/v1/{call}", methods=["POST", "OPTIONS"])
    async def widget_post(request: Request, slug: str, call: str) -> Response:
        if call not in ("session", "messages", "feedback"):
            return not_found()
        return await gateway.visit(request, slug, "visitor", f"/widget/v1/{call}")

    @router.api_route("/agents/{slug}/widget/v1/runs/{run_id}", methods=["GET", "OPTIONS"])
    async def widget_run(request: Request, slug: str, run_id: str) -> Response:
        if not _RUN.fullmatch(run_id) or KEY_PREFIX in run_id.lower():     # finding 9: a key in a path is never a run id
            return not_found()
        return await gateway.visit(request, slug, "visitor", f"/widget/v1/runs/{run_id}")

    @router.api_route("/agents/{slug}/widget/v1/runs/{run_id}/events", methods=["GET", "OPTIONS"])
    async def widget_events(request: Request, slug: str, run_id: str) -> Response:
        if not _RUN.fullmatch(run_id) or KEY_PREFIX in run_id.lower():
            return not_found()
        return await gateway.visit(request, slug, "visitor", f"/widget/v1/runs/{run_id}/events")

    @router.api_route("/agents/{slug}/widget/v1/runs/{run_id}/cancel", methods=["POST", "OPTIONS"])
    async def widget_cancel(request: Request, slug: str, run_id: str) -> Response:
        if not _RUN.fullmatch(run_id) or KEY_PREFIX in run_id.lower():
            return not_found()
        return await gateway.visit(request, slug, "visitor", f"/widget/v1/runs/{run_id}/cancel")

    @router.api_route("/agents/{slug}/widget/v1/runs/{run_id}/contact", methods=["POST", "OPTIONS"])
    async def widget_contact(request: Request, slug: str, run_id: str) -> Response:
        if not _RUN.fullmatch(run_id) or KEY_PREFIX in run_id.lower():
            return not_found()
        return await gateway.visit(request, slug, "visitor", f"/widget/v1/runs/{run_id}/contact")

    @router.api_route("/agents/{slug}/widget/v1/runs/{run_id}/checkin", methods=["POST", "OPTIONS"])
    async def widget_checkin(request: Request, slug: str, run_id: str) -> Response:
        if not _RUN.fullmatch(run_id) or KEY_PREFIX in run_id.lower():
            return not_found()
        return await gateway.visit(request, slug, "visitor", f"/widget/v1/runs/{run_id}/checkin")

    @router.api_route("/agents/{slug}/widget/v1/conversations/{conversation_id}/files", methods=["POST", "DELETE", "OPTIONS"])
    async def widget_files(request: Request, slug: str, conversation_id: str) -> Response:
        if not _CONVERSATION.fullmatch(conversation_id):
            return not_found()
        return await gateway.visit(request, slug, "visitor", f"/widget/v1/conversations/{conversation_id}/files")

    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]

    @router.api_route("/agents/{slug}/mcp", methods=["GET", "DELETE"])
    async def mcp_no_stream(slug: str) -> Response:
        # No server-initiated stream, no session to end (stateless): the Streamable HTTP answer for "not offered". Nothing is read or sent on.
        return envelope(405, "Use POST: this server sends no server-initiated stream and keeps no session.",
                        kind="invalid_request_error", code="method_not_allowed", headers={"Allow": "POST"})

    @router.api_route("/agents/{slug}/v1", methods=methods)
    async def bare(slug: str) -> Response:
        return not_found()

    @router.api_route("/agents/{slug}/v1/{rest:path}", methods=methods)
    async def nothing_else(slug: str, rest: str) -> Response:
        return not_found()   # the same for every other path and method; nothing is forwarded, no key is read

    @router.api_route("/agents/{slug}/mcp", methods=methods)
    async def mcp_nothing_else(slug: str) -> Response:
        return not_found()   # PUT, PATCH, OPTIONS, HEAD: the same 404 as any other path

    @router.api_route("/agents/{slug}/{rest:path}", methods=methods)
    async def under_agents(slug: str, rest: str) -> Response:
        return not_found()   # `/agents/<slug>/api/...` and the like: this app has nothing there

    return router


def team_chat_router(gateway: AgentGateway, authenticator: Any) -> APIRouter:
    """The team door, `/api/workspaces/<id>/team-chat/widget/v1/...`, the same calls as the visitor's door, each behind the
    person's Studio sign-in (`api.bearer`: signed out is 401 before anything is read) and `AgentGateway.team`'s checks."""
    from fastapi import Depends

    from agentogami.hosts.api import bearer
    signed_in = Depends(bearer(authenticator, team=True))   # A team member's door (an allow-listed team route)
    router = APIRouter(prefix="/api/workspaces/{ws_id}/team-chat/widget/v1", tags=["team-chat"])

    def run_path(run_id: str, tail: str = "") -> str | None:
        return None if not _RUN.fullmatch(run_id) or KEY_PREFIX in run_id.lower() else f"/widget/v1/runs/{run_id}{tail}"

    @router.get("/config")
    async def team_config(request: Request, ws_id: str, principal=signed_in) -> Response:
        return await gateway.team(request, principal, ws_id, "/widget/v1/config")

    @router.post("/{call}")
    async def team_post(request: Request, ws_id: str, call: str, principal=signed_in) -> Response:
        if call not in ("session", "messages", "feedback"):
            return not_found()
        return await gateway.team(request, principal, ws_id, f"/widget/v1/{call}")

    @router.get("/runs/{run_id}")
    async def team_run(request: Request, ws_id: str, run_id: str, principal=signed_in) -> Response:
        path = run_path(run_id)
        return not_found() if path is None else await gateway.team(request, principal, ws_id, path)

    @router.get("/runs/{run_id}/events")
    async def team_events(request: Request, ws_id: str, run_id: str, principal=signed_in) -> Response:
        from agentogami.hosts.auth import still_signed_in
        path = run_path(run_id, "/events")
        return not_found() if path is None else await gateway.team(
            request, principal, ws_id, path, recheck=lambda: still_signed_in(authenticator, request, principal, team=True))

    @router.post("/runs/{run_id}/{call}")
    async def team_run_post(request: Request, ws_id: str, run_id: str, call: str, principal=signed_in) -> Response:
        path = run_path(run_id, f"/{call}") if call in ("cancel", "contact", "checkin") else None
        return not_found() if path is None else await gateway.team(request, principal, ws_id, path)

    @router.api_route("/conversations/{conversation_id}/files", methods=["POST", "DELETE"])
    async def team_files(request: Request, ws_id: str, conversation_id: str, principal=signed_in) -> Response:
        if not _CONVERSATION.fullmatch(conversation_id):
            return not_found()
        return await gateway.team(request, principal, ws_id, f"/widget/v1/conversations/{conversation_id}/files")

    return router


def mount_gateway(app: Any, kernel: Any, golive: Any, config: GatewayConfig | None, *,
                  transport: httpx.AsyncBaseTransport | None = None, authenticator: Any = None) -> AgentGateway | None:
    """Mount the proxy on the platform app when this server serves agents AND has the developer platform's settings; else nothing is
    mounted (the paths are the UI's, not the app's). The gateway is kept on `app.state` for the host's exit (`close`)."""
    if config is None or not golive.configured:
        return None
    gateway = AgentGateway(kernel, golive, config, transport=transport)
    if not gateway.trusted_proxy:
        # finding 6: without the platform's proxy every caller is that proxy's one address, so the per-address limits of the
        # visitors and of failed keys count everyone together
        logger.warning("agent gateway: AGENTOGAMI_TRUST_PROXY is not 1, so every caller is counted under the proxy's one address")
    # DECISION-NEEDED: serve public chat pages from a separate origin (e.g. chat.agentogami.com) so tenant answers never share Studio's
    # cookie origin — owner/DevOps (security review, finding 3; today the visitor's door answers only JSON and event streams,
    # and the chat page's own files, under strict policies, on the platform's origin)
    app.include_router(agent_gateway_router(gateway))
    if authenticator is not None:
        app.include_router(team_chat_router(gateway, authenticator))    # A live team agent's team chat, signed-in people only
    app.state.agent_gateway = gateway
    return gateway
