"""Ready connections: one reviewed data file per outside system, `agentogami/data/connections/<slug>.yaml`.

A person who builds an agent names a system ("my Calendly"). The platform already knows how to reach it, how to sign in to it,
and which of its tools read and which write, because one small file says so. A contributor adds a system with a pull request
that holds that file and nothing else: there is no code per system. `docs/ADDING-A-CONNECTION.md` is the guide.

This module is pure data handling (no network, no import of the brain):

- `Entry` is the file format, and `schema_text()` its JSON Schema (`agentogami/schemas/connection-entry.schema.json`, written
  from the model so the two cannot drift);
- `problems(raw)` is every reason an entry may not ship: the format, a secret-shaped value, an address that is not https and
  public; `catalog()` loads the shipped entries that have none;
- `served_pin` and `reviewed_digest` are the reviewed-digest rule: an entry may mark a tool as a read, although the server sends
  no read-only mark, only while the read tools the server serves now still hash to the entry's `tools.reviewed_digest`
  (`reviewed_reads`). A changed tool, or a missing one, makes every reviewed read a write again. Dispatch stays the one place
  that classifies a call: the classes are recorded in the allowlist when the tools are listed (`hosts/client_mcp.discover`);
- `connector(entry)` is an http entry's requests (`tools.requests`) as the draft that `propose_connector` makes of an API's document:
  the same fields, checked by the same grammar (`connector_recipes.check`) and run by the same code, so a tool's class comes from
  what is sent, whatever the file says (`connector_recipes.is_read`: a GET, or a GraphQL text proven to be one query); the file says the
  same or it does not ship;
- `filled(entry, address)` puts the one part of the address that differs per account (`https://{shop}.vendor.example`, `reach.asks`) in
  its place: a single host label, so nothing the model or a person gives can lead a request or a key to another vendor's host;
- `find(query)` is what the designer's `find_connection` returns, and `staging(slug)` what `record_connection_need` with
  `catalog` stages: the address, the sign-in and the scopes come from the entry, never from the model.

The idea of "one reviewed manifest per server" is Hermes's (hermes-agent `optional-mcps/*/manifest.yaml`, MIT); the format and
the code here are our own.
"""
from __future__ import annotations

import datetime
import hashlib
import ipaddress
import json
import logging
import re
from collections.abc import Iterable, Mapping
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from agentogami.connector_recipes import is_read
from agentogami.graphql_reads import MAX_GRAPHQL_CHARS, operation

__all__ = ["CATALOG_VERSION", "Entry", "MAX_FOUND", "MAX_STEPS", "address_of", "catalog", "connector", "entry_for_url", "filled", "find", "load_entry", "problems",
           "reviewed_digest", "reviewed_reads", "schema_text", "served_pin", "staging"]

_log = logging.getLogger(__name__)

CATALOG_VERSION = 1
MAX_FOUND = 5            # NET-NEW: entries one find_connection answer gives (a person names one or two systems at a time)
MAX_STEPS = 5            # NET-NEW: plain steps for finding a key; more than five means the entry should explain less
MAX_NOTE_CHARS = 600     # NET-NEW: the note for the agent, about five lines
MAX_ALSO_CALLED = 12     # NET-NEW: other names a person may use for the system
MAX_PATH_CHARS = 512     # NET-NEW: the path of one request of a web API; the vendors' own are well under a hundred characters
MAX_ABOUT_CHARS = 300    # = the description a connector's tool may have (connector_recipes._tool)
MAX_ASK_CHARS = 200      # NET-NEW: the plain words that ask a person for the part of the address only they know
MAX_TOOLS = 40           # = client_mcp.MAX_TOOLS: the most tools an agent takes from one server
MAX_SCOPE_CHARS = 200    # = client_mcp.MAX_SCOPE_CHARS: the scope a sign-in asks for, joined with spaces

_SLUG = r"^[a-z][a-z0-9_]{0,31}$"                       # = the name of a client MCP server (client_mcp._NAME)
_TOOL = r"^[A-Za-z0-9._-]{1,128}$"                      # = a tool name a client MCP server may list (client_mcp._TOOL)
_SCOPE = r"^[A-Za-z0-9:._/+-]{1,100}$"                  # one RFC 6749 scope token, plain characters (client_mcp._SCOPE)
_HEADER = r"^[A-Za-z][A-Za-z0-9-]{0,63}$"               # = client_mcp._HEADER
_FIELD = r"^[a-z][a-z0-9_]{0,63}$"                      # = connector_recipes._NAME: a connector's tool and its inputs
_BLANK = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")       # the part of an address that differs per account
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")   # one label of a host name (RFC 1123), lower case
_SAMPLE = "example"                                     # stands in the blank where only the rest of the address is judged
_KEY_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
_DIGEST = r"^sha256:[0-9a-f]{64}$"
_PRIVATE_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home.arpa", ".corp", ".intranet")

_Text = Annotated[str, StringConstraints(min_length=1, max_length=200)]
_Tool = Annotated[str, StringConstraints(pattern=_TOOL)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Reach(_Strict):
    url: Annotated[str, StringConstraints(max_length=2048)] = Field(description=(
        "The vendor's own server address (https, public; for kind mcp the remote MCP endpoint). For kind http, when each account has a "
        "host of its own, its first label is {name}: https://{shop}.vendor.example/api."))
    asks: Annotated[str, StringConstraints(min_length=1, max_length=MAX_ASK_CHARS)] | None = Field(default=None, description=(
        "For an address with {name} in it: what to ask the person for, in plain words, with an example. They give only that part."))


class Auth(_Strict):
    type: Literal["oauth", "oauth_registered", "key", "client_credentials"] = Field(description=(
        "oauth: the person signs in on the card (the server registers clients itself); oauth_registered: needs an app the "
        "operator registers (not available yet); key: the person pastes one key on the card; client_credentials (kind http): the person "
        "pastes a client ID and a client secret, each on its own card, and the platform exchanges them for a short-lived token."))
    header: Annotated[str, StringConstraints(pattern=_HEADER)] | None = Field(default=None, description=(
        "For type key only: the header the key goes in. Leave it out to send the key as a bearer token."))
    token_url: Annotated[str, StringConstraints(max_length=2048)] | None = Field(default=None, description=(
        "For type client_credentials: the vendor's token address (https, public), with the same {name} as reach.url or none."))
    token_header: Annotated[str, StringConstraints(pattern=_HEADER)] | None = Field(default=None, description=(
        "For type client_credentials: the header the API reads the token from. Leave it out to send it as a bearer token."))


class Scopes(_Strict):
    read: list[Annotated[str, StringConstraints(pattern=_SCOPE)]] = Field(default_factory=list, max_length=20)
    write: list[Annotated[str, StringConstraints(pattern=_SCOPE)]] = Field(default_factory=list, max_length=20)


class Param(_Strict):
    name: Annotated[str, StringConstraints(pattern=_FIELD)]
    type: Literal["string", "integer", "number", "boolean"]
    required: bool = Field(default=False, description="Whether every call gives it. One that stands in the path is always required.")


class Request(_Strict):
    """What one tool of a web API sends: the fields a connector made in conversation has (agentogami/connector_recipes.py)."""
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = Field(description=(
        "GET is a read and is listed in tools.read; so is a POST whose graphql is one query. Every other request is a write and is listed "
        "in tools.write."))
    path: Annotated[str, StringConstraints(min_length=1, max_length=MAX_PATH_CHARS)] = Field(description=(
        "The path after reach.url, with {param} where an input goes."))
    query: dict[str, str | int | float | bool] = Field(default_factory=dict, description=(
        "The query string: a fixed value, or exactly {param}. An input that is not given is left out."))
    headers: dict[str, str] = Field(default_factory=dict, description="Fixed headers the API asks for (a version), never the key.")
    params: list[Param] = Field(default_factory=list, max_length=MAX_TOOLS)
    body: dict[str, Any] | None = Field(default=None, description=(
        "For a write: the JSON object it sends; a value that is exactly {param} is that input."))
    graphql: Annotated[str, StringConstraints(min_length=1, max_length=MAX_GRAPHQL_CHARS)] | None = Field(default=None, description=(
        "For a GraphQL API, instead of body, with method POST: the whole text of one query or one mutation, fixed. A query without a "
        "directive is a read; a text the platform cannot read is refused."))
    variables: dict[str, Any] = Field(default_factory=dict, description=(
        "With graphql: its variables by name; a value that is exactly {param} is that input. An input goes nowhere else."))
    description: Annotated[str, StringConstraints(min_length=1, max_length=MAX_ABOUT_CHARS)] = Field(description=(
        "What the agent reads about the tool: what it gives or changes, and what each input means. Your own words."))


class Tools(_Strict):
    reviewed_digest: Annotated[str, StringConstraints(pattern=_DIGEST)] | None = Field(default=None, description=(
        "The digest scripts/check_connection_entry.py prints: the read tools as the server served them on the day of review."))
    read: list[_Tool] = Field(default_factory=list, max_length=MAX_TOOLS)
    write: list[_Tool] = Field(default_factory=list, max_length=MAX_TOOLS)
    personal_data: list[_Tool] = Field(default_factory=list, max_length=MAX_TOOLS, description=(
        "The tools that show other people's data (each also listed in read or write)."))
    requests: dict[_Tool, Request] = Field(default_factory=dict, max_length=MAX_TOOLS, description=(
        "For kind http: what each tool sends, by its name, one for every tool in read and write. Without it the entry is not opened "
        "from the catalog."))


class Entry(_Strict):
    """One ready connection. The rules the JSON Schema cannot say are checked by the validator below and by `problems`."""
    catalog_version: Literal[1]
    slug: Annotated[str, StringConstraints(pattern=_SLUG)]
    name: _Text
    also_called: list[_Text] = Field(default_factory=list, max_length=MAX_ALSO_CALLED)
    what_it_gives: _Text
    kind: Literal["mcp", "http", "database", "email"]
    reach: Reach
    auth: Auth
    scopes: Scopes = Field(default_factory=Scopes)
    tools: Tools
    steps: list[Annotated[str, StringConstraints(min_length=1, max_length=300)]] = Field(default_factory=list,
                                                                                       max_length=MAX_STEPS)
    probe: _Tool = Field(description="One harmless read that takes no argument and proves the connection; listed in tools.read.")
    note: Annotated[str, StringConstraints(min_length=1, max_length=MAX_NOTE_CHARS)]
    source: Annotated[str, StringConstraints(max_length=2048)] = Field(description="The vendor's documentation page.")
    reviewed: datetime.date = Field(description="The date of the live check.")

    @model_validator(mode="after")
    def _rules(self):
        read, write = set(self.tools.read), set(self.tools.write)
        if len(read) != len(self.tools.read) or len(write) != len(self.tools.write):
            raise ValueError("a tool is listed twice")
        if read & write:
            raise ValueError(f"a tool is in both read and write: {sorted(read & write)}")
        if len(read | write) > MAX_TOOLS:
            raise ValueError(f"at most {MAX_TOOLS} tools")
        if not set(self.tools.personal_data) <= read | write:
            raise ValueError("every personal_data tool is also listed in read or write")
        if self.probe not in read:
            raise ValueError("the probe is one of the read tools")
        if self.kind == "mcp" and self.tools.reviewed_digest is None:
            raise ValueError("an mcp entry carries the reviewed_digest the live check printed")
        if self.tools.requests:
            self._requests_rules(read, write)
        if self.auth.header is not None and self.auth.type != "key":
            raise ValueError("auth.header is for a key only")
        if self.auth.type in ("key", "client_credentials") and not self.steps:
            raise ValueError("a key entry says in steps where the person finds the key")
        self._token_rules()
        self._address_rules()
        if len(" ".join(self.scopes.read)) > MAX_SCOPE_CHARS or len(" ".join(self.scopes.write)) > MAX_SCOPE_CHARS:
            raise ValueError(f"the scopes joined with spaces are at most {MAX_SCOPE_CHARS} characters")
        if len(self.also_called) != len({name.casefold() for name in self.also_called}):
            raise ValueError("a name is listed twice in also_called")
        return self

    def _token_rules(self):
        if self.auth.type != "client_credentials":
            if self.auth.token_url is not None or self.auth.token_header is not None:
                raise ValueError("auth.token_url and auth.token_header are for client_credentials only")
            return
        if self.kind != "http" or self.auth.token_url is None:
            raise ValueError("client_credentials is for kind http and names the vendor's token address in auth.token_url")
        if (self.auth.token_header or "").casefold() == "cookie":
            raise ValueError("auth.token_header is not a cookie")

    def _address_rules(self):
        """At most one part of the address is the person's own: the whole first label of the vendor's host, in `reach.url` and, with
        the same name, in `auth.token_url`. Everything after it is the file's, so a value can only ever name one account there."""
        blank = _blank(self.reach.url, "reach.url")
        if (blank is None) != (self.reach.asks is None):
            raise ValueError("reach.asks says what to ask for the {name} in reach.url: give both or neither")
        if blank is not None and self.kind != "http":
            raise ValueError("an address with {name} in it is for kind http only")
        if self.auth.token_url is not None and _blank(self.auth.token_url, "auth.token_url") not in (None, blank):
            raise ValueError("auth.token_url has another {name} than reach.url")

    def _requests_rules(self, read, write):
        if self.kind != "http":
            raise ValueError("tools.requests is for kind http only")
        if self.auth.type not in ("key", "client_credentials"):
            raise ValueError("an http entry with requests takes a key (auth.type key or client_credentials)")
        if set(self.tools.requests) != read | write:
            raise ValueError("tools.requests holds one request for each tool in read and write, and no other")
        held = _KEY_HEADERS | {name.casefold() for name in (self.auth.header, self.auth.token_header) if name}
        for name, request in self.tools.requests.items():
            if request.graphql is not None:
                try:
                    operation(request.graphql)
                except ValueError as error:
                    raise ValueError(f"{name}: {error}") from None
            reads = is_read(_sent(request))
            if name in read and not reads:
                raise ValueError(f"{name} is listed as a read but is sent as {request.method}: only a GET, or a POST whose graphql is one query "
                                 "without a directive, is a read, so list it in write")
            if name in write and reads:
                raise ValueError(f"{name} is listed as a write but is sent as {'GET' if request.graphql is None else 'a GraphQL query'}, which "
                                 "runs without asking: a read that changes something cannot be a tool")
            sent = [header for header in request.headers if header.casefold() in held]
            if sent:
                raise ValueError(f"{name} sends the header {sent[0]}: the platform adds the person's key, the file never does")
            loose = [param.name for param in request.params if not param.required and "{" + param.name + "}" in request.path]
            if loose:
                raise ValueError(f"{name}: {loose[0]} stands in the path, so it is required: true")


def _sent(request: Request) -> dict:
    """What a request sends and how, in the fields of a connector's tool (`connector_recipes.is_read` judges those)."""
    found = {"method": request.method, "path": request.path, "query": dict(request.query), "headers": dict(request.headers)}
    if request.body is not None:
        found.update(body=request.body, body_format="json")
    if request.graphql is not None:
        found["graphql"] = request.graphql
    if request.variables:
        found["variables"] = request.variables
    return found


# ---- the part of an address that differs per account ----------------------------------------------------------------------

def _blank(url: str, where: str) -> str | None:
    """The name of the one `{name}` in `url`, or None; ValueError when it stands anywhere but as the whole first label of a host that
    still names the vendor by itself (at least two labels), so that no value can reach a host the file does not name."""
    names = _BLANK.findall(url)
    if not names and "{" not in url and "}" not in url:
        return None
    match = re.match(r"https://\{([a-z][a-z0-9_]{0,31})\}((?:\.[a-z0-9-]+){2,})(?=[/:]|$)", url)
    if match is None or len(names) != 1 or url.count("{") != 1 or url.count("}") != 1:
        raise ValueError(f"{where}: a {{name}} stands once, as the whole first part of the vendor's own host (https://{{shop}}.vendor.example)")
    return match.group(1)


def filled(entry: Entry, address: str | None) -> Entry:
    """`entry` with the part of its address the person gave in place of `{name}`; the entry itself when it has none. ValueError in plain
    words for a value that is missing, not wanted, or more than the one label (a dot, a slash, an @, a port, a capital)."""
    blank = _blank(entry.reach.url, "reach.url")
    if blank is None:
        if address is not None:
            raise ValueError(f"{entry.name} has one fixed address, so it takes no address of the client's")
        return entry
    if address is None:
        raise ValueError(f"{entry.name} needs one part of its address first. Ask the client: {entry.reach.asks} "
                         "Then call record_connection_need again with that part in address.")
    if not isinstance(address, str) or not _LABEL.fullmatch(address):
        raise ValueError(f"the address of {entry.name} takes only the part in place of {{{blank}}} in {urlsplit(entry.reach.url).netloc}: "
                         "lowercase letters, digits and hyphens, nothing before or after it")
    token_url = entry.auth.token_url
    return entry.model_copy(update={
        "reach": entry.reach.model_copy(update={"url": entry.reach.url.replace(f"{{{blank}}}", address), "asks": None}),
        "auth": entry.auth.model_copy(update={"token_url": token_url and token_url.replace(f"{{{blank}}}", address)})})


def address_of(entry: Entry, url: Any) -> str | None:
    """The person's own part of `url`, when `url` is the address of `entry` with that part filled in; None otherwise."""
    blank = _blank(entry.reach.url, "reach.url")
    if blank is None or not isinstance(url, str):
        return None
    before, after = entry.reach.url.split(f"{{{blank}}}")
    given = url[len(before):len(url) - len(after)] if url.startswith(before) and url.endswith(after) else ""
    return given if _LABEL.fullmatch(given) else None


def schema_text() -> str:
    """The JSON Schema of the format, as `agentogami/schemas/connection-entry.schema.json` holds it."""
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema",
              "title": "A ready connection (agentogami/data/connections/<slug>.yaml)", **Entry.model_json_schema()}
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# ---- the checks every entry passes ---------------------------------------------------------------------------------------

def address_problem(url: Any) -> str | None:
    """Why `url` may not be an entry's address, or None: https, a public host name (no IP address, no loopback or private
    name), no password or key in it. The same guard as a client MCP server's address (`mcp_guard.checked_mcp_url`)."""
    from agentogami.adapters.http.mcp_guard import checked_mcp_url
    from agentogami.adapters.http.web import WebRequestRefused
    if not isinstance(url, str) or not url.startswith("https://"):
        return "is not an https address"
    try:
        checked_mcp_url(url, False)
    except WebRequestRefused:
        return "is not a public address (or carries a password or key)"
    host = (urlsplit(url).hostname or "").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "is a bare IP address; name the vendor's host"
    if "." not in host or host.endswith(_PRIVATE_SUFFIXES):
        return "is not a public host name"
    return None


def _strings(value: Any, path: str = ""):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _strings(key, f"{path}.<key>" if path else "<key>")
            yield from _strings(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _strings(item, f"{path}[{index}]")


def problems(raw: Any, *, slug: str | None = None) -> list[str]:
    """Every reason the entry `raw` (the parsed YAML) may not ship; empty when it may. `slug`: the file's name, which must be
    the entry's slug."""
    from agentogami.kernel.events.pasted_keys import find_pasted_keys
    found: list[str] = []
    for path, text in _strings(raw):
        if path == "tools.reviewed_digest":
            continue      # its pattern is checked by the format
        if find_pasted_keys(text):
            found.append(f"{path} holds a secret-shaped value; an entry never holds a secret")
    try:
        entry = Entry.model_validate(raw)
    except ValidationError as error:
        found.extend(f"{'.'.join(str(part) for part in item['loc']) or 'entry'}: {item['msg']}" for item in error.errors())
        return found
    judged = entry if entry.reach.asks is None else filled(entry, _SAMPLE)
    for path, url in (("reach.url", judged.reach.url), ("auth.token_url", judged.auth.token_url), ("source", entry.source)):
        why = None if url is None and path == "auth.token_url" else address_problem(url)
        if why:
            found.append(f"{path} {why}")
    for path, url in (("reach.url", judged.reach.url), ("auth.token_url", judged.auth.token_url)):
        parts = urlsplit(url or "")
        if parts.query or parts.fragment:
            found.append(f"{path} has a query or a fragment")
    if not found and entry.tools.requests:
        found.extend(_connector_problems(judged))
    if slug is not None and slug != entry.slug:
        found.append(f"the file is named {slug}.yaml but its slug is {entry.slug}")
    return found


def _connector_problems(entry: Entry) -> list[str]:
    """Why the platform's own connector grammar refuses the entry's requests; empty when they run as they are."""
    from agentogami.adapters.http import recipe
    plan = connector(entry)
    try:
        recipe.declaration_of(plan["draft"], name=entry.slug, owner=dict.fromkeys(("client_id", "tenant_id", "subject_id"), "check"),
                              operations=[*entry.tools.read, *entry.tools.write], probe=plan["probe"], auth=plan["auth"])
    except recipe.RecipeRefused as error:
        cause = f" ({error.__cause__})" if error.__cause__ is not None and str(error.__cause__) != str(error) else ""
        return [f"tools.requests: {error}{cause}"]
    return []


def connector(entry: Entry) -> dict | None:
    """The requests of an http entry as the draft the connector stager takes (the shape `adapters/http/spec_import` gives), how it
    takes its key and the read that tests it; None for an entry without requests. An entry whose address has a blank is `filled` first."""
    if entry.kind != "http" or not entry.tools.requests:
        return None
    tools = []
    for name in [*entry.tools.read, *entry.tools.write]:
        request = entry.tools.requests[name]
        tools.append({"name": name, **_sent(request), "params": [param.model_dump() for param in request.params],
                      "description": request.description})
    return {"draft": {"source": "catalog", "name": entry.name, "description": "", "warnings": [], "secret_refs": [], "operations": [],
                      "spec": {"base_url": entry.reach.url, "headers": {}, "tools": tools}},
            "auth": _connector_auth(entry), "probe": entry.probe}


def _connector_auth(entry: Entry) -> dict:
    if entry.auth.type == "client_credentials":
        return {"kind": "oauth2_client_credentials", "token_url": entry.auth.token_url, "scope": " ".join(entry.scopes.read) or None,
                **({"header": entry.auth.token_header} if entry.auth.token_header else {})}
    return {"kind": "header", "header": entry.auth.header} if entry.auth.header else {"kind": "bearer"}


def load_entry(path: Path) -> Entry:
    """The entry in the file `path`; ValueError naming each problem."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    found = problems(raw, slug=Path(path).stem)
    if found:
        raise ValueError(f"{Path(path).name}: " + "; ".join(found))
    return Entry.model_validate(raw)


def _folder() -> Path:
    return Path(str(resources.files("agentogami").joinpath("data", "connections")))


def catalog(folder: Path | None = None) -> dict[str, Entry]:
    """{slug: entry} of the entries in `folder` (default: the shipped catalog). An entry with a problem is left out and logged;
    the test suite refuses it before it ships. An empty or missing folder is an empty catalog."""
    if folder is None:
        return dict(_shipped())
    return _load(Path(folder))


@lru_cache(maxsize=1)
def _shipped() -> tuple[tuple[str, Entry], ...]:
    return tuple(_load(_folder()).items())


def _load(folder: Path) -> dict[str, Entry]:
    found: dict[str, Entry] = {}
    if not folder.is_dir():
        return found
    for path in sorted(folder.glob("*.yaml")):
        try:
            entry = load_entry(path)
        except (ValueError, OSError, yaml.YAMLError) as error:
            _log.warning("ready connection %s left out: %s", path.name, str(error)[:500])
            continue
        found[entry.slug] = entry
    return found


# ---- the reviewed-digest rule ---------------------------------------------------------------------------------------------

def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def served_pin(name: str, description: str | None, input_schema: Any) -> str:
    """The pin of one tool exactly as the server serves it: its name, its description (before the platform cleans it) and
    its input schema."""
    return "sha256:" + hashlib.sha256(_canonical(
        {"name": name, "description": description, "input_schema": input_schema})).hexdigest()


def reviewed_digest(pins: Mapping[str, str], reads: Iterable[str]) -> str | None:
    """The digest of the tools `reads` from `pins` ({tool name: served_pin}), or None when the server serves one of them no more."""
    reads = sorted(set(reads))
    if any(name not in pins for name in reads):
        return None
    return "sha256:" + hashlib.sha256(_canonical([[name, pins[name]] for name in reads])).hexdigest()


def reviewed_reads(entry: Entry | None, pins: Mapping[str, str]) -> frozenset[str]:
    """The tools `entry` may mark as reads for a server that serves `pins` now: all its reads while their digest is the
    reviewed one, none otherwise (each is then a write unless the server itself marks it read-only)."""
    if entry is None or entry.kind != "mcp" or not entry.tools.read or entry.tools.reviewed_digest is None:
        return frozenset()
    if reviewed_digest(pins, entry.tools.read) != entry.tools.reviewed_digest:
        return frozenset()
    return frozenset(entry.tools.read)


def entry_for_url(url: str, entries: Mapping[str, Entry] | None = None) -> Entry | None:
    """The mcp entry whose address is exactly `url`, or None."""
    for entry in (catalog() if entries is None else entries).values():
        if entry.kind == "mcp" and entry.reach.url == url:
            return entry
    return None


# ---- what the designer gets ----------------------------------------------------------------------------------------------

_SIGN_IN = {"oauth": "the person signs in on the card (a Sign in button); nothing to type",
            "key": "the person pastes one key on the card; steps say where to find it",
            "client_credentials": "the person pastes two values, a client ID and a client secret, each on its own card; steps say where to "
                                  "find them",
            "oauth_registered": "needs an app the platform operator registers, which is not available yet"}


def _summary(entry: Entry) -> dict:
    """What a lookup gives of one entry: a fixed list of fields, none of which is an address, a key or a token."""
    ready = (entry.kind == "mcp" and entry.auth.type != "oauth_registered") or connector(entry) is not None
    return {"slug": entry.slug, "name": entry.name, "what_it_gives": entry.what_it_gives, "kind": entry.kind,
            "sign_in": _SIGN_IN[entry.auth.type], "steps": list(entry.steps), "reads": list(entry.tools.read),
            "writes": list(entry.tools.write), "personal_data": list(entry.tools.personal_data), "note": entry.note,
            "open": (f"record_connection_need with catalog {entry.slug}"
                     + (f" and address; ask the client first: {entry.reach.asks}" if entry.reach.asks else "") if ready else
                     "not opened from the catalog yet: connect it as you would without it")}


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"[^\w.]+", text.casefold()) if word]


def find(query: str, entries: Mapping[str, Entry] | None = None) -> dict:
    """The entries that match `query` by name, slug or `also_called`, best first, at most MAX_FOUND."""
    entries = catalog() if entries is None else entries
    query = (query or "").strip().casefold()
    scored = []
    for entry in entries.values():
        names = [entry.slug, entry.name.casefold(), *(name.casefold() for name in entry.also_called)]
        if not query:
            score = 1
        elif query in names:
            score = 4
        elif any(name in query for name in names if len(name) >= 3):
            score = 3          # "my Calendly account" names Calendly
        elif any(word in name for word in _words(query) if len(word) >= 3 for name in names):
            score = 2          # "calend" is part of a name
        else:
            continue
        scored.append((-score, entry.name.casefold(), entry))
    scored.sort(key=lambda item: item[:2])
    return {"count": len(entries), "found": [_summary(entry) for _, _, entry in scored[:MAX_FOUND]]}


def staging(slug: str, entries: Mapping[str, Entry] | None = None, *, address: str | None = None, held: Any = None) -> dict | None:
    """What `record_connection_need` with `catalog: slug` stages, all from the entry: the server's name and address, how it is
    signed in to and the scope it asks for, the words of the card, and for a web API its `connector`. None when there is no such
    entry. `address` is the person's own part of an address with a blank; without it the part in `held` (the address of the connector
    already made of this entry) stays. ValueError in plain words when it is missing or not one label (`filled`)."""
    entry = (catalog() if entries is None else entries).get(slug)
    if entry is None:
        return None
    own_address = entry.reach.asks is not None
    entry = filled(entry, address if address is not None else address_of(entry, held))
    auth_kind = {"oauth": "oauth", "oauth_registered": "oauth_registered"}.get(
        entry.auth.type, "header" if entry.auth.header else "bearer")
    # what the person pastes, one card each, when it is more than one key: {the end of the value's ref: its name on the vendor's page}
    values = {"client_id": "client ID", "client_secret": "client secret"} if entry.auth.type == "client_credentials" else {}
    scope = " ".join(entry.scopes.read) or None
    made = connector(entry)
    # An MCP server's tools all come with it; a web API's change joins the agent only when the Brain names it
    changes = "Changes (each asks first): " if made is None else "Changes, only if the agent needs them (each asks first): "
    return {"slug": entry.slug, "name": entry.slug, "label": entry.name, "kind": entry.kind, "url": entry.reach.url, "auth_kind": auth_kind,
            "header": entry.auth.header, "scope": scope if auth_kind == "oauth" else None,
            "gives": entry.what_it_gives, "own_address": own_address, "service": f"{entry.name}: {entry.what_it_gives}"[:200],
            "card_scope": ("Reads: " + (", ".join(entry.tools.read) or "none") + ". " + changes
                           + (", ".join(entry.tools.write) or "none") + ".")[:512],
            "values": values, "connector": made, "personal_data": list(entry.tools.personal_data)}
