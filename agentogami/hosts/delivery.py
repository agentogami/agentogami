"""The client's integration surfaces (work item 05.53; release.md section 4 row 05.53, T05.53a-c).

A delivered agent has one host (`create_app`). This module is what turns on, beside the host's own `/api` routes, the
ways a client's people and systems reach it:

| Surface | Routes | Who may call it | Module |
|---|---|---|---|
| the OpenAPI docs | `GET /api/openapi.json`, `/api/docs` | anyone (the schema holds no value and no secret) | here |
| the OpenAI-compatible endpoint | `GET /v1/models`, `POST /v1/chat/completions` | a bearer token of the deploy file's table | `delivery_openai.py` |
| the MCP server (phase 2) | `POST /mcp` (a bearer key or the platform's assertion) | the same principals as `/v1` | `delivery_mcp.py` |
| the chat page and the embeddable widget | `/widget/v1/...` | a visitor of an allowed origin; optionally a signed end user | `delivery_widget.py` |

**Where it is switched on.** `deploy/<env>.delivery.yaml` beside the deploy file (`DeliveryConfig`). No file means none of
the surfaces exists: the host is what it was before 05.53. The file is the operator's, like the deploy file, and holds
only `{secret: name}` references, never a value. (The right home is a `delivery:` section of `DeploySpec`; that schema is
the compose lane's, so the section is kept in this sibling file until it moves.)

**every channel checks the audience.** A customer channel is the public widget (and the chat page, which is the
same channel in a full page). It is mounted only for an agent whose `audience` is `customer` on a deployment whose
`channels` declare `public_widget`; any other combination refuses the host's start (`DeliveryRefused`, one line, exit 2),
so a misconfigured internal agent never serves an anonymous visitor. The OpenAI-compatible endpoint is an authenticated
API: for an `internal` agent it answers only a token whose deployment record is client staff, never an end user's. No
anonymous API exists. A signed end-user identity is a customer identity and is never staff authority.

**Hermes.** The auth-first order, the 401 shape and the body cap are the host's own (`hosts/api.py`); the OpenAI
envelope and the chunk shapes are in `delivery_openai.py`.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator

from agentogami.contracts import SecretRef
from agentogami.hosts.delivery_limits import DeliveryLimits
from agentogami.hosts.settings import SettingsError

if TYPE_CHECKING:
    from agentogami.hosts.client import ClientFiles
    from agentogami.hosts.wiring import Kernel

__all__ = [
    "TEAM_SCOPES", "WIDGET_SCOPES",
    "DeliveryConfig", "DeliveryRefused", "WidgetConfig", "channel_problems", "delivery_file", "docs_router",
    "load_delivery", "normalize_origin", "normalize_starter", "normalize_starters",
]

logger = logging.getLogger(__name__)

RTL_LANGUAGES = frozenset({"fa", "ar", "he", "ur", "ps", "ckb", "ku", "sd", "yi", "dv", "ug"})

class DeliveryRefused(SettingsError):
    """A delivery file or its combination with the agent is refused (one line, never a value)."""


_Origin = str


def normalize_origin(value: str) -> str:
    """`scheme://host[:port]`, lower case, no path, query, fragment, user info or wildcard; anything else raises
    `ValueError`. An origin is compared whole (reference-connector-app's host-only match, with `*.` wildcards, is not adopted: a
    wildcard lets any subdomain, including a takeover, borrow the widget)."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("an origin is scheme://host[:port]")
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError:
        raise ValueError("an origin has a numeric port") from None
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in {"", "/"} or parts.query or parts.fragment
            or "*" in value or value.endswith("/") and parts.path != "/"):
        raise ValueError("an origin is scheme://host[:port], with no path, wildcard or user info")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def _origin(value: str) -> str:
    return normalize_origin(value)


MAX_STARTERS = 4          # NET-NEW: four fit a phone's first screen (the page shows at most four)
STARTER_CHARS = 120       # NET-NEW: a starter is one short question on a button; far under the page's MAX_INPUT_CHARS (4000)


def normalize_starter(value: str) -> str:
    """One starter question of the chat page: trimmed, one line of at most STARTER_CHARS characters, with at least one visible
    character (a letter, digit, punctuation or symbol: a lone zero-width joiner is not a question). It is the owner's text shown to
    visitors and sent as a visitor's message, so it follows the widget's plain-text rule (`_plain`: no NUL, no lone surrogate) and holds
    no control character and no line or paragraph separator (U+2028, U+2029). Format characters are kept inside a real question:
    Persian's zero-width joiner and the bidi marks. Nothing else is refused: the page draws the text, never as HTML or a link.
    Anything else raises `ValueError`."""
    if not isinstance(value, str):
        raise ValueError("a starter question is text")
    text = value.strip()
    if not 1 <= len(text) <= STARTER_CHARS:
        raise ValueError(f"a starter question is one to {STARTER_CHARS} characters")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("a starter question is UTF-8 text (a lone surrogate is not)") from None
    kinds = {unicodedata.category(char) for char in text}
    if kinds & {"Cc", "Zl", "Zp"}:
        raise ValueError("a starter question is one line of text, with no control character or line separator")
    if not any(kind[0] in "LNPS" for kind in kinds):
        raise ValueError("a starter question has at least one visible character")
    return text


def normalize_starters(values: Any) -> tuple[str, ...]:
    """The list form of `normalize_starter`: at most MAX_STARTERS, each cleaned, a repeated one kept once (order kept)."""
    if not isinstance(values, (list, tuple)):
        raise ValueError("starter questions are a list")
    if len(values) > MAX_STARTERS:
        raise ValueError(f"at most {MAX_STARTERS} starter questions")
    return tuple(dict.fromkeys(normalize_starter(item) for item in values))


_INTERNAL_AGENT_ID = re.compile(r"^ws_[0-9a-f]{12}$")


def shown_agent_name(name: str, fallback: str) -> str:
    """The name a customer or an integrator may see for the delivered agent (M8). A project exported before the export
    named the agent by what the person called it carries Studio's internal agent id (`ws_...`) as its name; that id is
    never shown as a title or a model id, `fallback` is (the delivered agent's generic title or model id)."""
    return fallback if _INTERNAL_AGENT_ID.fullmatch(name) else name


def readable_title(name: str, fallback: str) -> str:
    """`shown_agent_name` as a page or API title (e2e golden bakery D9). An agent's name is a spec name (`[A-Za-z0-9._-]`), so
    the export writes the name a person gave as lowercase words joined by '-'; a title shows them as words ("Nan e khoneh
    bakery assistant"). A name with a space (a title set elsewhere) or none to split is shown as it is."""
    shown = shown_agent_name(name, fallback)
    if shown == fallback or " " in shown or not re.search(r"[A-Za-z0-9][-_]+[A-Za-z0-9]", shown):
        return shown
    words = " ".join(part for part in re.split(r"[-_]+", shown) if part)
    return words[:1].upper() + words[1:]


_Language = Annotated[str, StringConstraints(pattern=r"^(auto|[a-z]{2,3}(-[A-Za-z0-9]{2,8})*)$")]


# The scopes a public widget's visitors may hold: reading the agent's own answers and knowledge, the read tools, the
# shop connector's read and (approval-gated) write, a kept query bound to the signed visitor, and (WR1) a
# connector recipe's write, which waits for client staff on its card every call. Adding a scope here is a reviewed code
# change.
WIDGET_SCOPES = frozenset({"text.read", "knowledge.read", "tools.read", "woocommerce.read", "woocommerce.write",
                           "visitor.read", "connectors.write", "memory.read", "memory.write",
                           "handoff.ask"})   # RF-53: a visitor may ask for a person; only the client's staff take it
# What a team member may hold on a team (internal) agent's team chat: the scopes the deployer gives the agent's staff token
# (golive_deployer.STAFF_SCOPES and the shop's) except `credentials.write`, plus the widget's own. A member is never client staff
# (an approval stays the team's, in Studio) and never the operator. Adding a scope here is a reviewed code change.
TEAM_SCOPES = WIDGET_SCOPES | frozenset({"tools.execute", "tasks.read", "tasks.write", "schedules.read", "schedules.write"})


class WidgetConfig(BaseModel):
    """The public chat channel (chat page and widget). `public_key` names the widget in the script tag and is not a
    secret; what keeps it from running up someone else's bill is `allowed_origins` (a browser always sends `Origin` on
    the calls the widget makes, and the host refuses any other). `account` is the tenant every visitor of the widget
    belongs to; `scopes` and `roles` are the whole authority a visitor has (the spec's roles still narrow it);
    the operator scope is never grantable here. `session_secret` signs the short-lived visitor token, `identity_secret`
    (optional) is shared with the client's server, which signs a signed-in user's id with it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    public_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{16,64}$")]
    allowed_origins: Annotated[tuple[_Origin, ...], Field(min_length=1, max_length=20)]
    account: Annotated[str, StringConstraints(pattern=r"\S", max_length=128)]
    scopes: tuple[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")], ...] = ()
    roles: tuple[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")], ...] = ()
    session_secret: SecretRef
    identity_secret: SecretRef | None = None
    identity_max_age_s: Annotated[int, Field(strict=True, ge=60, le=7 * 86400)] = 900
    session_ttl_s: Annotated[int, Field(strict=True, ge=300, le=7 * 86400)] = 12 * 3600
    title: Annotated[str, StringConstraints(min_length=1, max_length=80)] | None = None
    # Up to MAX_STARTERS questions the empty chat offers as buttons, each cleaned by `normalize_starter`. None: the page
    # offers none (a starter only ever comes from the agent's own design or its owner).
    starters: tuple[str, ...] | None = None
    language: _Language = "auto"
    # A team chat. The channel serves only the team members the platform names beside this agent's gateway secret
    # (`delivery_widget.WidgetGate.team_member`): no anonymous visitor, no client-signed identity. Only on an internal agent.
    team: bool = False
    # Who may attach a document to a message (hosts/widget_uploads.py): `off` (the default: the upload route does not exist for this
    # agent), `signed_in` (a visitor whose id the client's server signed, or a team member) or `anyone`. The agent's owner chooses it at Go live.
    uploads: Literal["off", "signed_in", "anyone"] = "off"

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _origins(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)):
            return tuple(_origin(item) for item in value)
        return value

    @field_validator("starters", mode="before")
    @classmethod
    def _starters(cls, value: Any) -> Any:
        return value if value is None else normalize_starters(value)

    @field_validator("account")
    @classmethod
    def _account(cls, value: str) -> str:
        if value == "*":
            raise ValueError("the account '*' is the client-wide tenant")
        return value

    @model_validator(mode="after")
    def _no_operator(self) -> WidgetConfig:
        grantable = TEAM_SCOPES if self.team else WIDGET_SCOPES
        refused = sorted(set(self.scopes) - grantable)
        if refused and self.team:
            raise ValueError(f"a team member of a team chat may only be granted {sorted(TEAM_SCOPES)}, not {refused}")
        if self.team and self.identity_secret is not None:
            raise ValueError("a team chat takes no client-signed identity: the platform names its members")
        if refused:
            # Security review S4: an allowlist, not a deny list. The visitor is anonymous or only a signed customer, so
            # nothing that writes the client's own state (`credentials.*`, `workspace.*`, `tasks.*`, `policy.*`, `code.*`,
            # `operator`, `admin`, ...) can be granted here, now or when a new scope family appears.
            raise ValueError(f"a visitor of the public widget may only be granted {sorted(WIDGET_SCOPES)}, not {refused}")
        if self.session_secret == self.identity_secret:
            raise ValueError("session_secret and identity_secret are two secrets")
        return self

    @property
    def direction(self) -> Literal["ltr", "rtl", "auto"]:
        if self.language == "auto":
            return "auto"
        return "rtl" if self.language.split("-")[0] in RTL_LANGUAGES else "ltr"


class DeliveryConfig(BaseModel):
    """`deploy/<env>.delivery.yaml`: which integration surfaces this host serves (the module docstring)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    docs: bool = False
    openai: bool = True
    openai_timeout_s: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 120.0
    # phase 2: the MCP server beside `/v1` (`POST /mcp`, hosts/delivery_mcp.py). Off unless the file says so; the go-live
    # deployer writes `mcp: true` for a customer agent. `agent_purpose` is one line the agent's card (`agent://card`) tells (the
    # export report's, copied by the deployer); at most 280 characters (NET-NEW, docs/REFERENCE-PARAMETERS.md "Developer platform").
    mcp: Annotated[bool, Field(strict=True)] = False     # (strict: a switch that opens a door is `true`, not "yes" or 1)
    agent_purpose: Annotated[str, StringConstraints(min_length=1, max_length=280)] | None = None
    limits: DeliveryLimits = Field(default_factory=DeliveryLimits)
    widget: WidgetConfig | None = None


def delivery_file(root: Path, env: str) -> Path:
    return root / "deploy" / f"{env}.delivery.yaml"


def load_delivery(client: ClientFiles) -> DeliveryConfig | None:
    """The client's delivery file, or `None` when it has none. Raises `DeliveryRefused` for a file that is not a
    mapping, has an unknown key, or holds a bad value; the message names the key and never the value."""
    path = delivery_file(client.root, client.env)
    if not path.is_file():
        return None
    where = f"deploy/{client.env}.delivery.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise DeliveryRefused(where, "is not readable YAML") from None
    if not isinstance(raw, dict):
        raise DeliveryRefused(where, "must be a mapping")
    try:
        config = DeliveryConfig.model_validate(raw)
    except ValidationError as refused:
        found = refused.errors(include_url=False, include_input=False, include_context=False)
        first = found[0]
        place = ".".join(str(part) for part in first["loc"]) or "(file)"
        raise DeliveryRefused(f"{where}:{place}", f"is refused: {first['msg']}") from None
    problems = channel_problems(client.spec, client.deploy, config)
    if problems:
        raise DeliveryRefused(where, problems[0])
    return config


def channel_problems(spec: Any, deploy: Any, delivery: DeliveryConfig | None) -> list[str]:
    """Why `delivery` may not be attached to this agent and deployment (empty when it may). The public widget
    needs the `customer` audience and a deployment that declares the `public_widget` channel; a token or Google sign-in entry whose user id
    starts `widget-` would be taken for a visitor and is refused. Used by `load_delivery` (the host refuses to start)
    and by any check that wants the same answer."""
    if delivery is None or delivery.widget is None:
        return []
    problems: list[str] = []
    widget = delivery.widget
    if widget.team:
        # The team chat is an internal agent's; it serves no anonymous visitor, so 's customer channel is not declared
        if spec.audience != "internal":
            problems.append("a team chat is for an internal agent; a customer agent's people use its public chat")
    else:
        if spec.audience != "customer":
            problems.append("the public chat widget is a customer channel; an internal agent cannot be attached to it")
        if "public_widget" not in deploy.channels:
            problems.append("the public chat widget needs `public_widget` in the deploy file's channels")
    # A token entry AND a Google allow entry: the kernel's authority finds a fixed entry before the widget's derived
    # identities, so an allow entry `widget-user:42` would give a signed-in shop customer 42 its roles and `client_staff`.
    google = deploy.identity.google
    for entry in (*deploy.identity.tokens, *(() if google is None else google.allow)):
        if entry.account == widget.account and entry.user.startswith("widget-"):
            problems.append("a token or Google sign-in user id may not start with `widget-` in the widget's account (it is a visitor's)")
            break
    return problems


# ---- the OpenAPI document (the schema itself is hosts/delivery_schema.py) ---------------------------------------------


_DOCS_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>API reference</title>
<style>
:root{color-scheme:light dark;--bg:#f6f7f9;--ink:#16212d;--muted:#526171;--line:#e3e8ee;--panel:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#101519;--ink:#e8edf2;--muted:#b2beca;--line:#26303a;--panel:#171e24}}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 system-ui,sans-serif}
main{max-width:56rem;margin:0 auto;padding:16px}h1{font-size:1.4rem}
.route{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:8px 0;overflow-wrap:anywhere}
.m{font-weight:700;margin-right:8px}p{margin:4px 0;color:var(--muted)}
</style></head>
<body><main><h1 id="title">API reference</h1><p id="note">Loading the routes.</p><div id="routes"></div>
<p><a href="/api/openapi.json">The OpenAPI document</a></p></main>
<script src="/api/docs.js"></script></body></html>
"""

_DOCS_JS = """(function () {
  fetch('/api/openapi.json').then(function (r) { return r.json(); }).then(function (doc) {
    document.getElementById('title').textContent = doc.info.title;
    document.getElementById('note').textContent = 'Send the token of your deployment as a bearer token.';
    var list = document.getElementById('routes');
    Object.keys(doc.paths).forEach(function (path) {
      Object.keys(doc.paths[path]).forEach(function (method) {
        var box = document.createElement('div'); box.className = 'route';
        var line = document.createElement('div');
        var m = document.createElement('span'); m.className = 'm'; m.textContent = method.toUpperCase();
        line.appendChild(m); line.appendChild(document.createTextNode(path));
        var note = document.createElement('p'); note.textContent = doc.paths[path][method].summary || '';
        box.appendChild(line); box.appendChild(note); list.appendChild(box);
      });
    });
  }).catch(function () { document.getElementById('note').textContent = 'The routes could not be loaded.'; });
})();
"""


def docs_router(app: Any, kernel: Kernel):
    """`GET /api/openapi.json`, `/api/docs` and `/api/docs.js`: the schema and a small page that lists its routes (no
    third-party script: the swagger bundle FastAPI links is a CDN file, which no dependency policy here allows). The
    schema is built once, on the first call, after every other router is mounted."""
    from fastapi import APIRouter
    from fastapi.responses import HTMLResponse, JSONResponse, Response

    from agentogami.hosts.delivery_schema import delivery_openapi

    router = APIRouter(prefix="/api")

    @router.get("/openapi.json", include_in_schema=False)
    async def openapi_document() -> JSONResponse:
        cached = getattr(app.state, "delivery_schema", None)
        if cached is None:
            cached = app.state.delivery_schema = delivery_openapi(app, kernel)
        return JSONResponse(cached)

    @router.get("/docs", include_in_schema=False)
    async def docs_page() -> HTMLResponse:
        return HTMLResponse(_DOCS_HTML, headers={"Content-Security-Policy": "default-src 'none'; script-src 'self'; "
                                                 "connect-src 'self'; style-src 'unsafe-inline'; base-uri 'none'"})

    @router.get("/docs.js", include_in_schema=False)
    async def docs_script() -> Response:
        return Response(_DOCS_JS, media_type="text/javascript")

    return router

